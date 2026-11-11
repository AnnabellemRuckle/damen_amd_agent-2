"""
agent/step2_analyze_manuals.py
Reads supplier PDF manuals, extracts all text, then uses Azure OpenAI to
identify and extract preventive maintenance sections for each vessel component.

(Older comments and function names in this file still say "Claude" — e.g.
_parse_claude_response — from an earlier version of the project. Every AI call
here goes to the Azure OpenAI deployment named by AZURE_OPENAI_DEPLOYMENT.)

This is STEP 2 of the pipeline and by far the largest module. It turns
manual files into a list of PMSection objects (one per maintenance job), which
agent/jobplans.py then turns into Word / HTML job plans.

PUBLIC ENTRY POINTS
    extract_pm_sections_auto(paths, ...)        ← used by server.py (web UI) and by
                                                  run_agent.py when no Excel is given.
                                                  The AI discovers the equipment itself.
    extract_pm_sections(paths, components, ...) ← used by run_agent.py when a component
                                                  register (step 1) is supplied. The AI
                                                  is restricted to those components.
    extract_manual_text(path)                   ← text extraction only (no AI); server.py
                                                  also uses it to pre-check uploads.

WHAT HAPPENS TO ONE MANUAL (extract_pm_sections_auto → _process_one)
    1. Read text          extract_manual_text()
                            .txt  → read as-is
                            .docx → python-docx, synthetic [PAGE n] markers
                            .pdf  → pdfplumber, page by page, producing
                                    "[PAGE n]" blocks plus "[TABLE DATA]",
                                    "[FOOTNOTES]" and "[FLOWCHART ...]" blocks.
                                    Fallbacks: .txt sidecar → PyMuPDF →
                                    Tesseract OCR → ocrmypdf.
    2. Translate          (only if AZURE_TRANSLATOR_KEY is set and the text
                            looks non-English) via Azure Translator REST API.
    3. Select text        Small manual (<100k chars): _smart_select_text keeps
                            the most maintenance-heavy pages.
                          Large manual: _select_text_chunks runs a cheap AI
                            "triage" call over page headings to find the
                            maintenance pages, then packs them into ≤
                            AMD_MAX_EXTRACTION_CHUNKS passes.
    4. Images             Embedded figures (+ high-detail renders of complex
                            table pages) are attached to the first AI call.
    5. Build prompt       SYSTEM_PROMPT_AUTO + gold examples (input/examples/)
                            + Damen guidelines (agent/guidelines.py).
                          User prompt = selected text, annotated with
                            [STEP n] / [SECTION: ...] tags, KEYTERMS, resolved
                            "see Table X" references and past reviewer
                            corrections (agent/feedback_patch.py).
    6. AI call            _cached_ai_call → _call_with_retry → _create_completion.
                            Responses are cached on disk in .cache/amd/ keyed by
                            file hash + prompt, so re-runs are free.
    7. Validate & repair  _validate_job_dict; invalid jobs get ONE targeted
                            repair call (_build_correction_prompt).
    8. Build PMSections   Raw dicts → PMSection, with source pages, figures,
                            per-field page refs, confidence score and a
                            "grounding" check that quotes really exist in the text.
    9. Clean up           _normalize_and_validate (Maximo interval format,
                            ontology names, labor/criteria consistency) then
                            _dedup_sections.
   10. Quality passes     _run_judge_pass (LLM-as-judge flags) and, for the
                            least confident jobs, _run_coherence_check.
    After all manuals: _cross_manual_synthesis merges the same equipment found
    in several manuals into one set of jobs (one extra AI call per component).

COST AND SAFETY RAILS
    USAGE (UsageTracker) counts tokens on every call and enforces
    AMD_MAX_COST_USD. ExtractionCancelled lets the web UI's Stop button end a
    run between pages / passes. _Heartbeat sends "still working" progress
    messages to the UI during slow stages.

FILES THIS MODULE READS / WRITES
    input/examples/<nnn>/          gold-standard few-shot examples (read)
    input/component_ontology.json  canonical equipment names (read)
    .cache/amd/*.json              cached AI responses (read/write)
    logs/confidence_features.jsonl confidence telemetry (append)

FILE LAYOUT (search for the "# ──" banners)
    errors & cost tracking → deployment adaptation → data structures (PMSection)
    → PDF text extraction → OCR → figures → translation → page selection
    → prompt helpers → AI call / parsing / validation → on-disk cache
    → cross-manual synthesis → extract_pm_sections (component-list mode)
    → SYSTEM_PROMPT_AUTO + gold examples → judge / coherence passes
    → confidence scoring → normalisation & dedup → extract_pm_sections_auto
"""

import os
import re
import json
import math
import time
import base64
import hashlib
import logging
import shutil
import difflib
import subprocess
import tempfile
import threading
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict, field
from typing import Optional
import pdfplumber
# The Azure endpoint used here is the OpenAI-compatible /openai/v1 route, so the
# plain OpenAI client (Bearer auth, standard paths) is the correct one.
from openai import OpenAI
import openai

from agent.guidelines import get_guidelines_prompt
from agent.config import CONFIG
from agent.feedback_patch import get_patch_store
from agent.flowchart_extract import extract_flowcharts_from_pdf
from agent.table_extract import extract_tables_docling
from agent import drawings as _drawings

try:
    import fitz as _fitz   # PyMuPDF — optional, used for image extraction
    _HAVE_FITZ = True
except ImportError:
    _HAVE_FITZ = False

logger = logging.getLogger(__name__)

# Default model deployment name. Callers can override it per run; the web UI
# and CLI both fall back to this when nothing else is given.
AZURE_DEPLOYMENT = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1")

# ── Token / cost telemetry ───────────────────────────────────────────────────
# Prices are per 1,000 tokens, sourced from Config (env-configurable). Defaults
# reflect published GPT-4.1 list pricing (USD): $0.002 / 1K in, $0.008 / 1K out.
_PRICE_INPUT_PER_1K  = CONFIG.price_input_per_1k
_PRICE_OUTPUT_PER_1K = CONFIG.price_output_per_1k


class CostLimitExceeded(RuntimeError):
    """Raised when a run's estimated spend would exceed the configured budget."""


class ExtractionCancelled(RuntimeError):
    """Raised when the caller asked to stop an in-flight extraction."""


class ManualReadError(ValueError):
    """A manual could not be read, with a reason a user can act on.

    Every unreadable file used to raise the same generic error, which the UI then
    reported as "no preventive-maintenance content found — this is probably a
    specification sheet". For a password-protected or damaged manual that is
    simply wrong, and it sends the user looking in the wrong place.
    """

    def __init__(self, filename: str, reason: str, advice: str):
        self.filename = filename
        self.reason = reason          # short machine-ish code
        self.advice = advice          # what the user should do
        super().__init__(f"{filename}: {advice}")


def _diagnose_unreadable_pdf(filepath: str) -> tuple[str, str]:
    """Work out WHY a PDF could not be read. Returns (reason, advice)."""
    filename = os.path.basename(filepath)
    try:
        size = os.path.getsize(filepath)
    except OSError:
        return ("missing", f"{filename} could not be opened.")

    if size == 0:
        return ("empty_file", f"{filename} is an empty file (0 bytes). "
                              "The upload may have failed — try again.")

    try:
        with open(filepath, "rb") as fh:
            header = fh.read(5)
    except OSError:
        header = b""

    if not header.startswith(b"%PDF"):
        return ("not_a_pdf",
                f"{filename} is not a PDF file despite its name. If it is a Word "
                "document or an image, export it to PDF first.")

    # Password protection is common on supplier manuals and is the single most
    # likely cause of an otherwise valid PDF refusing to open.
    if _HAVE_FITZ:
        try:
            doc = _fitz.open(filepath)
            needs_pass = bool(getattr(doc, "needs_pass", False))
            n_pages = len(doc)
            doc.close()
            if needs_pass:
                return ("encrypted",
                        f"{filename} is password-protected. Remove the password "
                        "(open it in a PDF reader and re-save without encryption) "
                        "and upload it again.")
            if n_pages == 0:
                return ("no_pages", f"{filename} contains no pages.")
        except Exception:
            # fitz refusing to open a %PDF file points at structural damage.
            return ("corrupt",
                    f"{filename} appears to be damaged or incompletely "
                    "downloaded. Try re-downloading it from the supplier.")

        # The file opens and has pages, yet no extractor found text. Ask PyMuPDF
        # directly: if it sees images but no characters, this is a scan; if it
        # sees neither, the page content stream is damaged.
        try:
            doc = _fitz.open(filepath)
            has_text = has_images = False
            for page in list(doc)[:20]:
                if (page.get_text() or "").strip():
                    has_text = True
                    break
                if page.get_images(full=True):
                    has_images = True
            doc.close()
            if has_images and not has_text:
                return ("scanned_no_text",
                        f"{filename} is a scanned PDF with no text layer. Run OCR "
                        "on it (or install ocrmypdf + Tesseract on the server) and "
                        "upload it again.")
            if not has_text:
                return ("corrupt",
                        f"{filename} opens but contains no readable text — the file "
                        "is likely damaged or incompletely downloaded. Try "
                        "re-downloading it from the supplier.")
        except Exception:
            pass

    return ("unreadable",
            f"{filename} could not be read. It may be damaged, encrypted, or a "
            "scan with no text layer — if it is a scan, run OCR on it first.")


def _check_cancelled(cancel_event) -> None:
    """Raise ExtractionCancelled if the caller's stop signal has been set.

    Cancellation is cooperative: the extraction cannot be killed mid-call, so it
    is checked at stage boundaries and between pages. A run stopped this way
    stops burning CPU and API spend within a few seconds.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise ExtractionCancelled("Extraction cancelled by the user.")


class UsageTracker:
    """Accumulates token usage across Azure OpenAI calls and estimates cost.

    Optionally enforces a hard budget (`max_cost_usd`); when set, `check_budget()`
    raises `CostLimitExceeded` once the estimated spend crosses the limit.
    """

    def __init__(self,
                 price_input_per_1k: float = _PRICE_INPUT_PER_1K,
                 price_output_per_1k: float = _PRICE_OUTPUT_PER_1K,
                 max_cost_usd: float = 0.0):
        self.price_input_per_1k = price_input_per_1k
        self.price_output_per_1k = price_output_per_1k
        self.max_cost_usd = max_cost_usd
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """Zero all counters (server.py does this at the start of each extraction)."""
        with self._lock:
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.total_tokens = 0
            self.calls = 0

    def add(self, prompt: int, completion: int, total: int) -> None:
        """Record the token counts reported by one API response."""
        with self._lock:
            self.prompt_tokens += int(prompt or 0)
            self.completion_tokens += int(completion or 0)
            self.total_tokens += int(total or 0)
            self.calls += 1

    @property
    def estimated_cost_usd(self) -> float:
        """Spend so far in USD, using the per-1k-token prices from Config."""
        return round(
            self.prompt_tokens / 1000.0 * self.price_input_per_1k
            + self.completion_tokens / 1000.0 * self.price_output_per_1k,
            4,
        )

    def check_budget(self) -> None:
        """Raise CostLimitExceeded if a positive budget has been crossed."""
        if self.max_cost_usd and self.estimated_cost_usd >= self.max_cost_usd:
            raise CostLimitExceeded(
                f"Estimated spend ${self.estimated_cost_usd:.4f} reached the "
                f"configured budget of ${self.max_cost_usd:.2f}. Run aborted."
            )

    def snapshot(self) -> dict:
        """Current totals as a plain dict (shown as the cost badge in the UI)."""
        return {
            "api_calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "max_cost_usd": self.max_cost_usd,
        }


# Module-level tracker updated by every _call_with_retry() call.
USAGE = UsageTracker(max_cost_usd=CONFIG.max_cost_usd)


def set_cost_budget(max_cost_usd: float) -> None:
    """Set (or clear with 0) the hard USD budget enforced during extraction."""
    USAGE.max_cost_usd = float(max_cost_usd or 0.0)


class _Heartbeat:
    """Emit a periodic 'still working' progress message during a long stage.

    Text extraction (pdfplumber + Docling + optional OCR) can run for minutes on
    a large manual or a constrained host, and used to emit nothing at all between
    "Reading manual…" and "Loaded manual…". With no output for minutes the UI is
    indistinguishable from a hung process, so every long stage now reports the
    elapsed time it has spent.

    Use as a context manager:
        with _Heartbeat(push, "Reading Foo.pdf"):
            ...slow work...
    """

    def __init__(self, push, label: str, interval: Optional[float] = None):
        self._push = push or (lambda msg, **kw: None)
        self._label = label
        self._interval = interval if interval is not None else CONFIG.heartbeat_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = 0.0

    def set_label(self, label: str) -> None:
        """Update the reported stage text, e.g. to add 'page 340/1200'."""
        self._label = label

    def _run(self) -> None:
        """Background thread body: push a message every `interval` seconds
        until __exit__ sets the stop event."""
        while not self._stop.wait(self._interval):
            elapsed = int(time.time() - self._started)
            mins, secs = divmod(elapsed, 60)
            pretty = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
            try:
                self._push(f"{self._label}… ({pretty} elapsed)", elapsed_seconds=elapsed)
            except Exception:      # a broken callback must never kill the stage
                return

    def __enter__(self) -> "_Heartbeat":
        self._started = time.time()
        if self._interval > 0:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    @property
    def elapsed(self) -> float:
        return time.time() - self._started


# ── Deployment capability adaptation ─────────────────────────────────────────
# Deployments differ in which sampling parameters they accept — reasoning models
# in particular reject `temperature` and `logprobs`. Those requests fail with a
# 400, and because the auxiliary passes swallow their exceptions, the failure is
# invisible: the judge and coherence passes simply never run. Learn what a
# deployment rejects, once, and stop sending it.
_TUNABLE_PARAMS = frozenset({
    "temperature", "top_p", "logprobs", "top_logprobs",
    "response_format", "presence_penalty", "frequency_penalty",
})
_UNSUPPORTED_PARAMS: dict[str, set[str]] = {}
_UNSUPPORTED_LOCK = threading.Lock()


def _rejected_params(exc) -> set[str]:
    """Return the parameter name(s) a BadRequestError blames, if any."""
    rejected: set[str] = set()

    for source in (getattr(exc, "param", None),
                   ((getattr(exc, "body", None) or {}).get("error") or {}).get("param")
                   if isinstance(getattr(exc, "body", None), dict) else None):
        if isinstance(source, str) and source:
            rejected.add(source.split(".")[0])

    if not rejected:
        msg = str(exc).lower()
        # Only infer from the message when it actually says "unsupported"; other
        # 400s (e.g. "messages must contain the word json") name a parameter
        # without that parameter being the thing at fault.
        if any(k in msg for k in ("unsupported", "not supported", "does not support")):
            rejected.update(name for name in _TUNABLE_PARAMS if name in msg)

    return rejected & _TUNABLE_PARAMS


def _create_completion(client, deployment: str, **kwargs):
    """chat.completions.create() that adapts to what the deployment supports.

    Drops parameters already known to be rejected, and on a 400 naming a
    parameter, records it and retries once without it.
    """
    with _UNSUPPORTED_LOCK:
        known_bad = set(_UNSUPPORTED_PARAMS.get(deployment, ()))
    for name in known_bad:
        kwargs.pop(name, None)

    try:
        return client.chat.completions.create(model=deployment, **kwargs)
    except openai.BadRequestError as exc:
        rejected = _rejected_params(exc)
        if not rejected or not any(name in kwargs for name in rejected):
            raise
        with _UNSUPPORTED_LOCK:
            _UNSUPPORTED_PARAMS.setdefault(deployment, set()).update(rejected)
        logger.info(
            "  Deployment %r rejected %s — retrying without it and omitting it "
            "from later calls.", deployment, ", ".join(sorted(rejected)),
        )
        for name in rejected:
            kwargs.pop(name, None)
        return client.chat.completions.create(model=deployment, **kwargs)


# Roughly 4 characters per token for English technical prose. Only used for
# up-front estimates shown to the user; billing always uses the reported usage.
_CHARS_PER_TOKEN = 4
# Measured size of the system prompt (rules + guidelines + examples) that is
# resent with every extraction call. Recomputed lazily so config changes apply.
_SYSTEM_PROMPT_TOKENS_CACHE: dict[str, int] = {}


def _system_prompt_tokens() -> int:
    """Approximate token cost of the system prompt sent with every call."""
    if "n" not in _SYSTEM_PROMPT_TOKENS_CACHE:
        try:
            size = len(SYSTEM_PROMPT_AUTO) + len(get_guidelines_prompt()) + 400
        except Exception:
            size = len(SYSTEM_PROMPT_AUTO) + 400
        _SYSTEM_PROMPT_TOKENS_CACHE["n"] = size // _CHARS_PER_TOKEN
    return _SYSTEM_PROMPT_TOKENS_CACHE["n"]


def _estimate_extraction_cost(chunks: list[str]) -> str:
    """Human-readable estimate of what the extraction passes will cost.

    The system prompt is resent with every pass, so multi-pass extraction costs
    noticeably more than its extra text alone suggests. Showing the figure before
    the spend happens is the point.
    """
    sys_tokens = _system_prompt_tokens()
    in_tokens = sum(sys_tokens + len(c) // _CHARS_PER_TOKEN for c in chunks)
    # Output is small relative to input for this task; assume a full response.
    out_tokens = len(chunks) * min(CONFIG.max_completion_tokens, 4000)
    usd = (in_tokens / 1000 * USAGE.price_input_per_1k
           + out_tokens / 1000 * USAGE.price_output_per_1k)
    return f"~{in_tokens:,} input tokens, est. ${usd:.2f}"


def _record_usage(response) -> None:
    """Add one API response's token usage to the module tracker.

    Used by the auxiliary passes (judge, coherence) that call the client directly
    instead of going through _call_with_retry — without this their tokens are
    invisible to both the cost badge and the budget guardrail.
    """
    u = getattr(response, "usage", None)
    if u is None:
        return
    USAGE.add(
        getattr(u, "prompt_tokens", 0) or 0,
        getattr(u, "completion_tokens", 0) or 0,
        getattr(u, "total_tokens", 0) or 0,
    )


# ── Data structures ──────────────────────────────────────────────────────────

@dataclass
class ManualText:
    """The extracted text of one manual, as returned by extract_manual_text().

    full_text is a single string of "[PAGE n]\\n..." blocks. Those page markers
    are load-bearing: page selection, chunking, source-page references and
    figure extraction all locate content by searching for them.
    """
    filename: str
    filepath: str
    total_pages: int
    full_text: str
    extraction_method: str          # "pdfplumber" | "fallback"
    warnings: list = field(default_factory=list)   # e.g. ["likely_scanned"]
    source_language: str = ""       # ISO 639-1 code when non-English, e.g. "nl"


# A procedure step written "a. ...", "b) ..." is a sub-step of the main step
# before it (e.g. the heating-element cleaning steps copied in under "Check and
# clean the heating elements"). Main steps carry no number prefix.
SUB_STEP_RE = re.compile(r"^\s*\(?([a-z])[.)]\s+")


def main_step_indices(tasks: list) -> list[int]:
    """Positions in `tasks` of the main (numbered) steps, skipping sub-steps."""
    out, seen_main = [], False
    for i, t in enumerate(tasks):
        if not (seen_main and SUB_STEP_RE.match(str(t))):
            out.append(i)
            seen_main = True
    return out


def steps_from_text(text: str) -> list[str]:
    """Steps typed in the review screen (one per line) back into a task list.

    A step can carry extra lines the manual prints under it ("!ATTENTION: Hot
    water may remain in the unit!"); the screen shows those indented, so an
    indented line that is not itself an "a." sub-step joins the step above it.
    """
    tasks: list[str] = []
    for line in (text or "").split("\n"):
        if not line.strip():
            continue
        if tasks and line[:1] in (" ", "\t") and not SUB_STEP_RE.match(line):
            tasks[-1] += "\n" + line.strip()
        else:
            tasks.append(line.strip())
    return tasks


@dataclass
class PMSection:
    """A single preventive maintenance JOB (one procedure at one frequency).

    Maps directly to a Damen Maximo job plan: `title`/`interval`/`tasks`(procedure)
    plus the optional template fields below (Labor, Criteria, etc.). Fields not
    found in the manual are left blank and completed manually in Maximo.

    This is the central data object of the whole project:
      - step 2 (this file) creates it from the AI's JSON (field names match the
        JSON keys described in SYSTEM_PROMPT_AUTO / agent/guidelines.py),
      - server.py sends it to the browser as JSON (to_dict) for review/editing
        and rebuilds it from the edited JSON,
      - agent/jobplans.py renders each one as a Word .docx and Maximo HTML.
    Adding a field therefore usually means touching all three places.
    """
    component_tag: str
    component_name: str
    supplier: str
    source_manual: str
    section_title: str
    interval: str            # e.g. "1 Day(s)", "250 running hours", "Monthly"
    tasks: list[str]         # the numbered Procedure steps
    safety_notes: str
    tools_required: str
    estimated_duration: str  # e.g. "0.1 hours"
    raw_excerpt: str
    # ── Damen job-plan template fields (optional; blank = complete in Maximo) ──
    title: str = ""            # Jobplan "Title" (e.g. "Drain Separator Manually")
    procedure_title: str = ""  # blue procedure heading (e.g. "Drain Condensate from Separator")
    labor: str = ""            # e.g. "OLM - CHIEF"
    criteria: str = ""         # e.g. "Sailing"
    classification: str = "N/A"
    work_type: str = "PM"      # PM | CERT | IN
    cautions: str = ""         # risk-of-damage cautions (separate from safety warnings)
    notes: str = ""            # informational notes
    damen_recommendation: str = ""   # Damen-added best-practice additions
    damen_clarification: str = ""    # Damen-added clarifications for vague OEM text
    spare_parts: list = field(default_factory=list)  # [{description, quantity}, ...]
    source_pages: str = ""           # e.g. "23", "23-25", "12, 47"
    field_pages: dict = field(default_factory=dict)  # per-field page refs {"tasks": "10", "cautions": "8"}
    field_excerpts: dict = field(default_factory=dict)  # per-field verbatim source quotes for PDF highlighting
    # [{"b64", "ext"}, ...]; drawings the job refers to also carry
    # "page", "caption" and "after_step" (placed after that main step).
    figure_b64: list = field(default_factory=list)
    # Tables the procedure refers to, as text so they can be copied and translated:
    # [{"caption", "headers": [...], "rows": [[...]], "after_step": int}, ...]
    tables: list = field(default_factory=list)
    confidence: float = 0.0          # 0..1 model self-rated extraction confidence
    confidence_reason: str = ""      # short justification for the confidence score
    grounding_verified: Optional[bool] = None  # True=quotes found in source, False=not found, None=not checked
    judge_flags: list = field(default_factory=list)  # rubric items failed in LLM-as-judge pass
    # ── Two-phase interval fields (Round 6) ──────────────────────────────────
    phase_1_interval: str = ""       # one-time trigger e.g. "First 250 running hours"
    interval_conjunction: str = ""   # "then" | "or_whichever_first" | "and" | ""
    # ── LOTO / safety step tagger fields (Round 6) ───────────────────────────
    step_types: list = field(default_factory=list)   # parallel to tasks: ["PROCEDURE_STEP", ...]
    requires_isolation: bool = False # True when job requires physical energy isolation
    isolation_type: str = ""         # "electrical"|"hydraulic"|"pneumatic"|"mechanical"|"thermal"
    # ── Translation metadata ─────────────────────────────────────────────────
    source_language: str = ""        # ISO code if manual was translated, e.g. "nl", "de", ""

    @property
    def needs_review(self) -> bool:
        """True when the job should be flagged for a human to verify."""
        return bool(self.confidence) and self.confidence < 0.6

    def to_dict(self) -> dict:
        """All fields as a dict, minus the (large) base64 figure images."""
        d = asdict(self)
        d.pop("figure_b64", None)   # exclude large binary blobs from synthesis prompts
        return d


# ── PDF text extraction ──────────────────────────────────────────────────────

# Docling table detection is by far the most expensive non-AI step (a full
# layout-model pass over the PDF). It is needed in three places per manual —
# text extraction, the table-vision fallback and any re-read — so results are
# memoised per file identity (path + size + mtime) for the life of the process.
_DOCLING_CACHE: dict[tuple, dict[int, list[str]]] = {}
_DOCLING_CACHE_LOCK = threading.Lock()
_DOCLING_CACHE_MAX = 8


def _file_identity(path: str) -> tuple:
    """(path, size, mtime) — cheap identity key that changes when the file does."""
    try:
        st = os.stat(path)
        return (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return (os.path.abspath(path), -1, -1)


# Page indices (0-based) where pdfplumber saw a complex table that Docling did
# not cover, recorded during the main text pass so the table-vision fallback does
# not have to re-open the PDF and re-run extract_tables() over every page.
_COMPLEX_TABLE_PAGES: dict[tuple, list[int]] = {}


def _docling_tables_cached(filepath: str) -> dict[int, list[str]]:
    """extract_tables_docling() memoised per file. Always returns a dict."""
    if not CONFIG.enable_docling:
        return {}
    key = _file_identity(filepath)
    with _DOCLING_CACHE_LOCK:
        if key in _DOCLING_CACHE:
            return _DOCLING_CACHE[key]
    try:
        tables = extract_tables_docling(filepath)
    except Exception as exc:
        logger.debug("  DoclingTableExtractor failed (non-fatal): %s", exc)
        tables = {}
    with _DOCLING_CACHE_LOCK:
        if len(_DOCLING_CACHE) >= _DOCLING_CACHE_MAX:
            _DOCLING_CACHE.pop(next(iter(_DOCLING_CACHE)), None)
        _DOCLING_CACHE[key] = tables
    return tables


def _is_header_row(cells: list[str]) -> bool:
    """Return True when a table row looks like a column-header row.

    A cell is counted as header-like when it contains alphabetic characters,
    is short (< 40 chars), and is not purely numeric/punctuation.
    At least 60% of non-empty cells must meet this bar — stricter than 50%
    so that rows like ["250", "Replace filter"] are correctly treated as data.
    """
    non_empty = [c for c in cells if c]
    if not non_empty:
        return False
    label_like = sum(
        1 for c in non_empty
        if re.search(r"[A-Za-z]", c) and len(c) < 40
        and not re.fullmatch(r"[\d\s.,/\-–()\[\]]+", c)  # not purely numeric/punctuation
    )
    return label_like / len(non_empty) >= 0.6


def _format_table_with_headers(tbl: list[list]) -> list[str]:
    """Format a pdfplumber table as header-labelled rows.

    The first row that looks like a header is used to prefix each subsequent
    cell value with its column name, e.g. "Interval: 250h | Action: Inspect seal".
    This gives the LLM direct context about which column holds the interval
    vs. the procedure description, dramatically reducing mis-classification.
    Falls back to plain pipe-delimited rows when no header row is detected.
    """
    if not tbl:
        return []

    rows_text: list[str] = []
    headers: list[str] = []

    for row in tbl:
        cells = [str(c or "").replace("\n", " ").strip() for c in row]
        if not any(cells):
            continue

        if not headers and _is_header_row(cells):
            headers = cells
            rows_text.append("[TABLE HEADER] " + " | ".join(h for h in headers if h))
        else:
            if headers:
                labeled = []
                for h, v in zip(headers, cells):
                    if v:
                        labeled.append(f"{h}: {v}" if h else v)
                # Append any extra cells beyond the header count
                for v in cells[len(headers):]:
                    if v:
                        labeled.append(v)
                if labeled:
                    rows_text.append(" | ".join(labeled))
            else:
                row_str = " | ".join(c for c in cells if c)
                if row_str:
                    rows_text.append(row_str)

    return rows_text


def _extract_text_pdfplumber(filepath: str, progress=None,
                             cancel_event=None) -> tuple[str, int]:
    """Extract text from PDF using pdfplumber. Returns (text, page_count).

    progress: optional callable(pages_done, pages_total) invoked every few pages
    so the caller can report "page 340 of 1200" instead of an opaque wait.
    cancel_event: optional threading.Event; when set, parsing aborts between
    pages with ExtractionCancelled.

    Cancellation is checked directly rather than inside `progress`, because
    reporting failures are deliberately swallowed here and would take the
    cancellation signal down with them.

    Tables are formatted with header-labelled cells (see _format_table_with_headers)
    so the LLM can distinguish the Interval column from Action/Description columns.

    Multi-page table stitching: if the last table on page N had a header row, and
    the first table on page N+1 has the same column count but no header row, the
    previous page's header is injected so the model sees a self-contained table.
    This handles maintenance schedule tables that span 3-8 pages in supplier manuals.

    FlowExtract: vector flowcharts are pre-detected via PyMuPDF and injected as
    [FLOWCHART PROCEDURE: ...] blocks so the LLM can linearize them from both
    text scaffold and page image.
    """
    pages_text: list[str] = []
    # Header row from the last table on the previous page; used for continuation detection.
    last_page_header: list[str] | None = None
    # Pages carrying a complex table Docling did not cover, recorded here so the
    # table-vision fallback can reuse this pass instead of re-scanning the PDF.
    complex_table_pages: list[int] = []

    # Pre-compute flowchart text per page (0-based index) using PyMuPDF.
    # Returns {} immediately if PyMuPDF is unavailable or no flowcharts found.
    flowchart_map: dict[int, str] = {}
    if _HAVE_FITZ:
        try:
            flowchart_map = extract_flowcharts_from_pdf(filepath)
            if flowchart_map:
                logger.info(
                    "  FlowExtract: flowcharts detected on page(s) %s",
                    ", ".join(str(p + 1) for p in sorted(flowchart_map)),
                )
        except Exception as exc:
            logger.debug("  FlowExtract failed (non-fatal): %s", exc)

    # Pre-compute Docling table structures (1-based page number → list of table strings).
    # Docling's TableFormer correctly handles merged cells and spanning header rows that
    # pdfplumber collapses into garbage on complex maintenance schedule tables.
    # Falls back to pdfplumber tables per-page when Docling finds nothing on that page.
    docling_table_map = _docling_tables_cached(filepath)

    with pdfplumber.open(filepath) as pdf:
        n_pages = len(pdf.pages)
        for i, page in enumerate(pdf.pages):
            # Checked before each page's work, outside any try/except, so a stop
            # request takes effect within one page rather than being swallowed.
            _check_cancelled(cancel_event)
            # One extraction pass per page; the footnote scan reuses its words.
            text, page_words = _extract_page_text_column_aware(page)
            footnotes = _extract_page_footnotes(page, page_words)
            if footnotes:
                text = text + "\n[FOOTNOTES]\n" + footnotes
            # Inject flowchart linearization when a flowchart was detected on this page.
            if i in flowchart_map:
                text = text + "\n" + flowchart_map[i]
            table_parts: list[str] = []
            this_page_last_header: list[str] | None = None

            page_1based = i + 1
            if page_1based in docling_table_map:
                # Docling found structured tables on this page — use them.
                # They preserve merged cells and spanning headers.
                table_parts.extend(docling_table_map[page_1based])
                logger.debug(
                    "  Page %d: using %d Docling table(s) (merged-cell-aware)",
                    page_1based, len(docling_table_map[page_1based]),
                )
            else:
                # pdfplumber fallback for pages without Docling coverage.
                page_tables = page.extract_tables() or []
                # A multi-row, multi-column table here is a candidate for the
                # high-detail vision pass. Recording it now means the fallback
                # never has to re-open the PDF and re-run extract_tables() —
                # which, with Docling absent, meant a second full pass over
                # every page of every manual.
                if any(len(t) > 3 and len(t[0] or []) > 3 for t in page_tables if t):
                    complex_table_pages.append(i)
                for tbl in page_tables:
                    if not tbl:
                        continue

                    first_cells = [str(c or "").strip() for c in tbl[0]]
                    is_continuation = (
                        last_page_header is not None
                        and not _is_header_row(first_cells)
                        and len(first_cells) == len(last_page_header)
                    )

                    if is_continuation:
                        stitched = [last_page_header] + list(tbl)
                        rows_text = _format_table_with_headers(stitched)
                        if rows_text:
                            table_parts.append(
                                "[CONTINUED FROM PREVIOUS PAGE]\n" + "\n".join(rows_text)
                            )
                        logger.debug(
                            "  Page %d: stitched continuation table (%d cols)",
                            page_1based, len(first_cells),
                        )
                    else:
                        rows_text = _format_table_with_headers(tbl)
                        if rows_text:
                            table_parts.append("\n".join(rows_text))

                    for row in tbl:
                        cells = [str(c or "").strip() for c in row]
                        if _is_header_row(cells):
                            this_page_last_header = cells

            last_page_header = this_page_last_header

            page_content = text
            if table_parts:
                page_content += "\n[TABLE DATA]\n" + "\n---\n".join(table_parts)

            pages_text.append(f"[PAGE {i+1}]\n{page_content}")

            # pdfplumber caches every parsed object on the page and keeps it for
            # the lifetime of the PDF object. Without flushing, a large manual
            # accumulates the whole document in memory and the worker is
            # OOM-killed part-way through — the single biggest failure mode on
            # a small host.
            try:
                page.flush_cache()
            except Exception:
                pass

            # Reporting only — failures here must never abort the parse, hence
            # the broad catch. Cancellation is handled above, not in here.
            if progress is not None and (i % 5 == 0 or i == n_pages - 1):
                try:
                    progress(i + 1, n_pages)
                except Exception:
                    pass

    _COMPLEX_TABLE_PAGES[_file_identity(filepath)] = complex_table_pages
    return "\n\n".join(pages_text), n_pages


def _words_to_lines(word_list: list) -> str:
    """Group extracted words back into visual lines, top-to-bottom, left-to-right."""
    if not word_list:
        return ""
    sorted_words = sorted(word_list, key=lambda w: (round(w["top"] / 5) * 5, w["x0"]))
    lines: list[str] = []
    current_line: list[str] = []
    current_y: float | None = None
    for w in sorted_words:
        y = round(w["top"] / 5) * 5
        if current_y is None or y == current_y:
            current_line.append(w["text"])
            current_y = y
        else:
            if current_line:
                lines.append(" ".join(current_line))
            current_line = [w["text"]]
            current_y = y
    if current_line:
        lines.append(" ".join(current_line))
    return "\n".join(lines)


def _column_gutter(words: list, page_width: float) -> Optional[float]:
    """x of the empty strip between two text columns, or None for one column.

    Words merely landing in the right half is not enough: full-width text has
    plenty of those, and splitting it cut sentences in two ("2. Drain the
    tanks completely, open" … "the drain and air inlet valves."). A real
    two-column page has a vertical strip near the middle that (almost) no
    word crosses; a single-column page has words crossing every such x.
    """
    allowed = max(2, int(len(words) * 0.02))   # a heading may span both columns
    best_x, best_n = None, None
    for i in range(36):                          # 0.35 … 0.65 of the page width
        x = page_width * (0.35 + i * 0.30 / 35)
        n = sum(1 for w in words if w["x0"] < x < w["x1"])
        if best_n is None or n < best_n:
            best_x, best_n = x, n
    return best_x if best_n is not None and best_n <= allowed else None


def _extract_page_text_column_aware(page) -> tuple[str, list]:
    """Extract a page's text, correcting two-column layouts. Returns (text, words).

    Detects two-column layouts by checking how many words land in the right half
    of the page. When >= 20% of words are in the right half, splits and sorts each
    column independently so the LLM receives a correct left→right reading order
    instead of the interleaved stream that pdfplumber normally produces.

    The extracted words are returned so callers do not have to walk the page a
    second time. Single-column pages used to extract_words() to test for columns,
    discard the result, then call extract_text() — re-reading every character of
    every page. Rebuilding the text from the words already in hand produces an
    identical token stream and removes that second pass.
    """
    words = page.extract_words(x_tolerance=3, y_tolerance=3) or []
    if not words:
        return (page.extract_text(x_tolerance=2, y_tolerance=2) or ""), []

    mid_x = _column_gutter(words, page.width)
    if mid_x is None:
        return _words_to_lines(words), words
    left_words = [w for w in words if w["x0"] < mid_x]
    right_words = [w for w in words if w["x0"] >= mid_x]

    if len(right_words) < max(3, len(words) * 0.20):
        return _words_to_lines(words), words

    col1 = _words_to_lines(left_words)
    col2 = _words_to_lines(right_words)
    return (col1 + "\n\n[COLUMN BREAK]\n\n" + col2), words


def _extract_page_footnotes(page, words: Optional[list] = None) -> str:
    """Return text from the bottom 8% of the page (footnote area).

    Supplier manuals frequently qualify PM intervals in footnotes (e.g.
    "¹ For tropical climates halve the interval"). Capturing these separately
    prevents them from being mixed into the main body text and ensures the
    LLM sees them as a distinct annotation block.

    When the page's words have already been extracted, the footer is filtered
    out of them by position. Cropping and re-extracting was a third full text
    pass over every page — measured at roughly as much time as reading the page
    in the first place.
    """
    try:
        footer_top = page.height * 0.92
        if words:
            footer_words = [w for w in words if w["top"] >= footer_top]
            text = _words_to_lines(footer_words).strip()
        else:
            footer_region = page.crop((0, footer_top, page.width, page.height))
            text = (footer_region.extract_text() or "").strip()
        if len(text) > 10:
            return text
    except Exception:
        pass
    return ""


_APPENDIX_HEADER_RE = re.compile(
    r"^\s*((?:Table|Figure|Fig|Appendix|Annex)\s+[\w\.\-]+)[:\s–\-]+(.{5,80})",
    re.IGNORECASE | re.MULTILINE,
)

_CROSS_REF_RE = re.compile(
    r"\b(?:see|refer\s+to|per|as\s+per|according\s+to|detailed\s+in|specified\s+in|"
    r"listed\s+in|shown\s+in|described\s+in|given\s+in)\s+"
    r"(?:appendix|table|figure|fig\.?|annex|section|paragraph)\s+[\w\.\-]+",
    re.IGNORECASE,
)


def _build_appendix_index(full_text: str) -> dict[str, str]:
    """Build a {REFERENCE_KEY: context_snippet} index from named tables/appendices.

    Scans the full document text for lines like 'Table A-1: Torque Values' or
    'Appendix B: Lubricant Specifications' and records the following 600 chars.
    Called once per manual; used by _resolve_cross_references to inject the
    actual referenced values inline when a PM task says 'see Appendix B'.
    """
    index: dict[str, str] = {}
    for m in _APPENDIX_HEADER_RE.finditer(full_text):
        ref_key = m.group(1).strip().upper()
        start = m.start()
        context = full_text[start:start + 600].strip()
        index[ref_key] = context
    return index


def _resolve_cross_references(text: str, appendix_index: dict[str, str]) -> str:
    """Inject appendix content inline when text contains a cross-reference.

    Example: 'Tighten bolts to torque specified in Table A-3' becomes
    'Tighten bolts to torque specified in Table A-3\\n[REFERENCED: TABLE A-3]:\\n...'
    Each unique reference is injected only once to avoid bloating the prompt.
    """
    if not appendix_index:
        return text

    injections: list[str] = []
    seen: set[str] = set()

    for m in _CROSS_REF_RE.finditer(text):
        ref_tokens = set(m.group(0).upper().split())
        best_key: str | None = None
        best_score = 0
        for key in appendix_index:
            score = len(ref_tokens & set(key.upper().split()))
            if score > best_score:
                best_score = score
                best_key = key

        if best_key and best_score >= 1 and best_key not in seen:
            seen.add(best_key)
            injections.append(f"\n[REFERENCED: {best_key}]:\n{appendix_index[best_key][:400]}")

    return text + "".join(injections) if injections else text


_DOCX_PARAS_PER_PAGE = 45   # approximate; Word has no fixed page boundary in the XML


def _extract_text_docx(filepath: str) -> tuple[str, int]:
    """Extract text and tables from a Word manual. Returns (text, page_count).

    Suppliers ship .docx manuals regularly, and python-docx is already a
    dependency, so refusing them was an artificial limitation.

    Word stores no reliable page boundaries, so synthetic [PAGE n] markers are
    emitted every _DOCX_PARAS_PER_PAGE paragraphs. Everything downstream — text
    selection, chunking, source-page references — is built around those markers,
    and an approximate reference is far more useful than none.
    """
    from docx import Document as _Docx

    doc = _Docx(filepath)
    blocks: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            blocks.append(text)

    # Tables carry the maintenance schedules, so format them the same way the
    # PDF path does — header-labelled rows the model can read unambiguously.
    for table in doc.tables:
        rows: list[list[str]] = []
        for row in table.rows:
            rows.append([cell.text.replace("\n", " ").strip() for cell in row.cells])
        formatted = _format_table_with_headers(rows)
        if formatted:
            blocks.append("[TABLE DATA]\n" + "\n".join(formatted))

    if not blocks:
        return "", 0

    pages: list[str] = []
    for i in range(0, len(blocks), _DOCX_PARAS_PER_PAGE):
        chunk = blocks[i: i + _DOCX_PARAS_PER_PAGE]
        pages.append(f"[PAGE {len(pages) + 1}]\n" + "\n".join(chunk))
    return "\n\n".join(pages), len(pages)


def _extract_text_pymupdf(filepath: str) -> tuple[str, int]:
    """Extract text with PyMuPDF. Returns (text, page_count) or ("", 0).

    PyMuPDF has a far more forgiving parser than pdfplumber: it recovers from
    damaged cross-reference tables, unusual generators and partially downloaded
    files that make pdfplumber give up entirely. Used as a second chance before
    declaring a manual unreadable, so a slightly malformed supplier PDF still
    produces job plans instead of an error.
    """
    if not _HAVE_FITZ:
        return "", 0
    try:
        doc = _fitz.open(filepath)
    except Exception as exc:
        logger.debug("  PyMuPDF could not open %s: %s", os.path.basename(filepath), exc)
        return "", 0
    try:
        if getattr(doc, "needs_pass", False):
            return "", 0
        pages: list[str] = []
        for i, page in enumerate(doc):
            try:
                pages.append(f"[PAGE {i+1}]\n{page.get_text() or ''}")
            except Exception:
                pages.append(f"[PAGE {i+1}]\n")
        return "\n\n".join(pages), len(doc)
    finally:
        _close_quietly(doc)


def _extract_text_fallback(filepath: str) -> tuple[str, int]:
    """Fallback: read .txt counterpart if PDF extraction yields nothing."""
    txt_path = filepath.replace(".pdf", ".txt")
    if os.path.exists(txt_path):
        with open(txt_path, "r", encoding="utf-8") as f:
            content = f.read()
        return content, content.count("\n[PAGE") + 1
    return "", 0


def _is_likely_scanned(text: str, n_pages: int) -> bool:
    """Return True when extracted text is too sparse to be a text-layer PDF."""
    if n_pages == 0:
        return False
    words = len(re.findall(r"\b\w{3,}\b", text))
    return (words / n_pages) < 50


def _extract_images_b64(filepath: str, page_indices: list[int],
                        max_images: int = 6) -> list[str]:
    """Extract images from PDF pages for the vision pass using PyMuPDF.

    For each page: tries embedded XObject bitmaps first; falls back to a
    rendered pixmap when no embedded images are found (catches vector diagrams).
    Scanned pages (no font layer) are rendered at 180 DPI with gamma enhancement
    for better vision-model interpretation.

    Returns a list of base64-encoded JPEG/PNG strings.
    Falls back to an empty list if PyMuPDF is not installed or extraction fails.
    Only images larger than 5 KB are included (skips icons / decorative elements).
    """
    if not _HAVE_FITZ or not page_indices:
        return []
    results: list[str] = []
    try:
        doc = _fitz.open(filepath)
        for pg_idx in page_indices:
            if len(results) >= max_images or pg_idx >= len(doc):
                break
            page = doc[pg_idx]
            page_added = False
            for img_info in page.get_images(full=True):
                if len(results) >= max_images:
                    break
                try:
                    raw = doc.extract_image(img_info[0])
                    data = raw.get("image", b"")
                    if len(data) > 5_000:
                        results.append(base64.b64encode(data).decode())
                        page_added = True
                except Exception:
                    pass
            # Fallback: render the page when no usable XObjects found
            if not page_added and len(results) < max_images:
                try:
                    img_bytes = _render_page_pixmap(page, is_scanned=_page_is_scanned(page))
                    if len(img_bytes) > 5_000:
                        results.append(base64.b64encode(img_bytes).decode())
                except Exception:
                    pass
        doc.close()
    except Exception as exc:
        logger.debug("Image extraction skipped (%s)", exc)
    return results


_TESSERACT_CACHE: dict[str, Optional[str]] = {}


def _find_tesseract() -> Optional[str]:
    """Locate the Tesseract binary, on PATH or in its usual install locations.

    The Windows installer does not add itself to PATH, so a perfectly good OCR
    engine would otherwise sit unused and every scanned manual would come back
    empty.
    """
    if "path" in _TESSERACT_CACHE:
        return _TESSERACT_CACHE["path"]

    found = shutil.which("tesseract")
    if not found:
        candidates = [
            os.path.expandvars(r"%ProgramFiles%\Tesseract-OCR\tesseract.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Tesseract-OCR\tesseract.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Tesseract-OCR\tesseract.exe"),
            "/usr/bin/tesseract", "/usr/local/bin/tesseract",
            "/opt/homebrew/bin/tesseract",
        ]
        found = next((c for c in candidates if os.path.isfile(c)), None)

    _TESSERACT_CACHE["path"] = found
    if found:
        logger.info("  OCR: using Tesseract at %s", found)
    return found


def _ocr_with_tesseract(filepath: str, max_pages: int = 0,
                        lang: str = "eng", progress=None,
                        cancel_event=None) -> str:
    """OCR a scanned PDF by rendering pages and reading them with Tesseract.

    Deliberately does NOT go through ocrmypdf: that produces a searchable PDF
    and therefore also needs Ghostscript, which is an extra (elevated) install.
    All this pipeline needs is the text, and PyMuPDF can already rasterise the
    pages, so driving Tesseract directly removes a whole dependency chain.

    Returns page-marked text, or "" when OCR is unavailable or produced nothing.
    """
    exe = _find_tesseract()
    if not exe or not _HAVE_FITZ:
        return ""

    try:
        doc = _fitz.open(filepath)
    except Exception as exc:
        logger.warning("  OCR: could not open %s: %s", os.path.basename(filepath), exc)
        return ""

    pages_out: list[str] = []
    total = 0
    try:
        total = len(doc)
        limit = min(total, max_pages) if max_pages else total
        for idx in range(limit):
            _check_cancelled(cancel_event)
            try:
                # 300 DPI is the accuracy sweet spot for Tesseract on scans.
                pix = doc[idx].get_pixmap(dpi=300)
                png = pix.tobytes("png")
            except Exception as exc:
                logger.debug("  OCR: render failed on page %d: %s", idx + 1, exc)
                continue

            try:
                proc = subprocess.run(
                    [exe, "stdin", "stdout", "-l", lang, "--psm", "1"],
                    input=png, capture_output=True, timeout=120,
                )
                text = proc.stdout.decode("utf-8", errors="replace").strip()
            except subprocess.TimeoutExpired:
                logger.warning("  OCR: page %d timed out", idx + 1)
                continue
            except Exception as exc:
                logger.debug("  OCR: tesseract failed on page %d: %s", idx + 1, exc)
                continue

            if text:
                pages_out.append(f"[PAGE {idx + 1}]\n{text}")
            if progress is not None:
                try:
                    progress(idx + 1, limit)
                except Exception:
                    pass
    finally:
        _close_quietly(doc)

    if pages_out:
        logger.info("  OCR: recovered text from %d of %d page(s) via Tesseract",
                    len(pages_out), total)
    return "\n\n".join(pages_out)


def _run_ocr(filepath: str) -> Optional[str]:
    """Run OCR on a scanned PDF. Returns path to OCR'd temp file, or None on failure.

    Tries the ocrmypdf Python API first, then falls back to the CLI subprocess.
    Requires ocrmypdf + Tesseract to be installed.
    """
    out_path = None
    try:
        tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        tmp.close()
        out_path = tmp.name

        # Python API (preferred)
        try:
            import ocrmypdf
            ocrmypdf.ocr(filepath, out_path, skip_text=True,
                         progress_bar=False, quiet=True)
            logger.info("  OCR completed via ocrmypdf Python API")
            return out_path
        except ImportError:
            pass
        except Exception as e:
            logger.debug("  ocrmypdf Python API failed: %s", e)

        # CLI fallback
        result = subprocess.run(
            ["ocrmypdf", "--skip-text", "--quiet", filepath, out_path],
            capture_output=True, timeout=180,
        )
        if result.returncode == 0:
            logger.info("  OCR completed via ocrmypdf CLI")
            return out_path
        logger.warning("  ocrmypdf CLI failed (rc=%d): %s",
                       result.returncode, result.stderr.decode(errors="replace")[:200])
    except FileNotFoundError:
        logger.warning("  ocrmypdf not found — install it with: pip install ocrmypdf")
    except subprocess.TimeoutExpired:
        logger.warning("  OCR timed out after 3 minutes")
    except Exception as e:
        logger.warning("  OCR failed: %s", e)

    if out_path:
        try:
            os.unlink(out_path)
        except OSError:
            pass
    return None


def _parse_source_pages(source_pages_str: str) -> list[int]:
    """Parse source_pages string (e.g. '23', '23-25', '12, 47') → 0-indexed page indices."""
    indices: list[int] = []
    for part in re.split(r"[,;]", source_pages_str or ""):
        part = part.strip()
        m = re.match(r"(\d+)\s*[-–]\s*(\d+)", part)
        if m:
            indices.extend(range(int(m.group(1)) - 1, int(m.group(2))))
        elif part.isdigit():
            indices.append(int(part) - 1)
    return [i for i in indices if i >= 0]


def _infer_source_page(full_text: str, *candidates: str) -> str:
    """Find the [PAGE N] block that contains any of the candidate text strings.

    Tries each candidate in order. Uses progressively shorter needles but never
    below 20 chars to avoid false matches on common short phrases.
    Returns the page number string (e.g. "5") or "" if not found.
    """
    if not full_text:
        return ""
    for raw in candidates:
        text = (raw or "").strip()
        if len(text) < 20:
            continue
        for length in (120, 60, 20):
            needle = text[:length].strip()
            if len(needle) < 20:
                continue
            pos = full_text.find(needle)
            if pos != -1:
                last_page = ""
                for m in re.finditer(r'\[PAGE (\d+)\]', full_text[:pos]):
                    last_page = m.group(1)
                if last_page:
                    return last_page
    return ""


def _extract_pages_text(source_text: str, source_pages: str, padding: int = 2) -> str:
    """Return the portion of source_text that covers the specified page range.

    Expands by `padding` pages either side so that cross-boundary text is captured.
    Falls back to the first 5 000 chars when source_pages is empty or unresolvable.
    """
    page_nums: set[int] = set()
    for part in re.split(r"[,\s\-–]+", source_pages):
        try:
            page_nums.add(int(part.strip()))
        except ValueError:
            pass
    if not page_nums:
        return source_text[:5_000]

    expanded = {p + off for p in page_nums for off in range(-padding, padding + 1)}
    parts: list[str] = []
    for m in re.finditer(r"\[PAGE (\d+)\]", source_text):
        if int(m.group(1)) in expanded:
            end = source_text.find("[PAGE ", m.end())
            parts.append(source_text[m.start(): end if end != -1 else len(source_text)])
    return " ".join(parts) if parts else source_text[:5_000]


def _grounding_score(quote: str, haystack: str) -> float:
    """Return the best approximate match ratio of `quote` in `haystack`.

    Uses a sliding window so short quotes are not penalised by the full haystack
    length. Normalises both strings (lowercase, collapsed whitespace) before
    comparison to handle minor OCR/encoding differences.
    """
    q = " ".join(quote.lower().split())
    h = " ".join(haystack.lower().split())
    if not q or not h:
        return 0.0
    if q in h:
        return 1.0
    q_len = len(q)
    window = q_len + 30
    step = max(1, q_len // 3)
    best = 0.0
    for start in range(0, max(1, len(h) - window + 1), step):
        ratio = difflib.SequenceMatcher(
            None, q, h[start: start + window], autojunk=False
        ).ratio()
        if ratio > best:
            best = ratio
        if best >= 0.9:
            break
    return best


def _verify_grounding(section: "PMSection", source_text: str) -> bool:
    """Check whether the extracted values can be traced back to the source text.

    Gathers the section's raw_excerpt and field_source_quotes, then checks each
    against the relevant pages of the source text using fuzzy matching (≥ 0.82
    similarity via difflib).  Returns True when at least one quote verifies.

    A False result does not mean the extraction is wrong — the model may have
    paraphrased or the quote may span a page boundary — but it is a strong signal
    that the job deserves human review, so confidence is reduced downstream.
    """
    quotes: list[str] = []
    if section.raw_excerpt and len(section.raw_excerpt) > 15:
        quotes.append(section.raw_excerpt[:250])
    for v in section.field_excerpts.values():
        if v and len(v) > 10:
            quotes.append(v[:120])

    if not quotes:
        return False   # nothing to verify

    search_text = _extract_pages_text(source_text, section.source_pages, padding=2)

    for quote in quotes:
        if _grounding_score(quote, search_text) >= 0.82:
            return True
    return False


def _page_is_scanned(page) -> bool:
    """Return True when a PDF page has no font resources — i.e. it is a scanned image.

    Used to decide whether to apply image enhancement before the vision pass.
    Pages without fonts contain only raster XObjects (scans), so the text layer
    was created by OCR or is absent — contrast enhancement helps the vision model.
    """
    try:
        return len(page.get_fonts()) == 0
    except Exception:
        return False


def _render_page_pixmap(page, is_scanned: bool = False) -> bytes:
    """Render a PDF page to JPEG bytes, with enhancement for scanned content.

    Scanned pages are rendered at 180 DPI (vs 120 for normal pages) for sharper
    detail, and gamma correction (0.75) is applied to lift shadows and improve
    the visibility of faded or low-contrast ink — the two most impactful
    preprocessing steps for vision-model comprehension of aged marine manuals.
    """
    dpi = 180 if is_scanned else 120
    pix = page.get_pixmap(dpi=dpi)
    if is_scanned:
        pix.gamma_with(0.75)   # lifts mid-tones on faded/yellowed scans
    return pix.tobytes("jpeg")


def _render_uncovered_table_pages(filepath: str, max_pages: int = 3) -> list[str]:
    """Render pages where Docling missed table structure as high-DPI images for GPT-4.1 vision.

    Docling handles merged/spanning-header tables well but occasionally misses tables on
    pages with mixed content (text + small schedule tables). pdfplumber on those pages
    produces linearised garbage. Rendering the page as a high-DPI image lets GPT-4.1
    read the table structure visually — the 'detail: high' flag gives a 2048×2048
    tile analysis vs the 512×512 tile used for diagram images.

    Returns: list of base64 JPEG strings (at most max_pages).
    Empty when PyMuPDF is unavailable or no uncovered complex table pages exist.

    The candidate pages are recorded during the main text-extraction pass. This
    used to re-open the PDF and call extract_tables() on every page — a second
    full table pass per manual whose results were thrown away, and one that got
    *more* expensive when Docling was unavailable, because then no page could be
    skipped as already-covered.
    """
    if not _HAVE_FITZ:
        return []

    key = _file_identity(filepath)
    fallback_indices = _COMPLEX_TABLE_PAGES.get(key)
    if fallback_indices is None:
        # Called without a preceding text pass (e.g. directly from a test).
        # Fall back to scanning, then record it so this happens at most once.
        docling_pages = set(_docling_tables_cached(filepath).keys())
        fallback_indices = []
        try:
            with pdfplumber.open(filepath) as pdf:
                for i, page in enumerate(pdf.pages):
                    if (i + 1) in docling_pages:
                        continue
                    tables = page.extract_tables() or []
                    if any(len(t) > 3 and len(t[0] or []) > 3 for t in tables if t):
                        fallback_indices.append(i)   # 0-based for PyMuPDF
        except Exception as exc:
            logger.debug("_render_uncovered_table_pages: pdfplumber scan failed: %s", exc)
            return []
        _COMPLEX_TABLE_PAGES[key] = fallback_indices

    if not fallback_indices:
        return []

    results: list[str] = []
    try:
        doc = _fitz.open(filepath)
        for pg_idx in fallback_indices[:max_pages]:
            if pg_idx >= len(doc):
                continue
            try:
                pix = doc[pg_idx].get_pixmap(dpi=200)
                img_bytes = pix.tobytes("jpeg")
                if len(img_bytes) > 5_000:
                    results.append(base64.b64encode(img_bytes).decode())
                    logger.info(
                        "  TableVision: page %d queued for high-detail vision (%.1f KB)",
                        pg_idx + 1, len(img_bytes) / 1024,
                    )
            except Exception as exc:
                logger.debug("  TableVision: render failed page %d: %s", pg_idx + 1, exc)
        doc.close()
    except Exception as exc:
        logger.debug("_render_uncovered_table_pages: fitz open failed: %s", exc)

    return results


def _open_pdf_for_figures(filepath: str):
    """Open a PDF once so every section's figure extraction can share it.

    Returns None when PyMuPDF is unavailable or the file is not a PDF; callers
    pass the result straight through and the per-section helper falls back to
    opening the file itself.
    """
    if not _HAVE_FITZ or not filepath.lower().endswith(".pdf"):
        return None
    try:
        return _fitz.open(filepath)
    except Exception as exc:
        logger.debug("  Could not open PDF for figure extraction: %s", exc)
        return None


def _close_quietly(doc) -> None:
    """Close a PyMuPDF document, ignoring None and any error on close."""
    if doc is not None:
        try:
            doc.close()
        except Exception:
            pass


# Figure filters — supplier manuals print their logo on every page, often as
# several thin bitmap strips, and without these filters that logo was the only
# "figure" a job plan got (AMD engineer feedback: "just the logo of the OEM").
_FIG_MIN_SIDE_PX = 100        # smaller on either side → icon / bullet
_FIG_MAX_ASPECT = 5.0         # wider or taller than 5:1 → strip / banner / rule
_FIG_REPEAT_SHARE = 0.2       # same bitmap, same place on ≥20 % of pages → letterhead
_FIG_HEADER_BAND = 0.15       # placed entirely in top 15 % of the page
_FIG_FOOTER_BAND = 0.90       # ... or entirely below 90 % of the page height
_REPEATED_SIZES_CACHE: dict[tuple, set] = {}


def _image_placements(page, img_info) -> set[tuple]:
    """(width, height, x, y) signatures of one bitmap's placements on a page.

    Position is rounded to 10 pt so tiny layout jitter still matches.
    """
    try:
        rects = page.get_image_rects(img_info[0])
    except Exception:
        rects = []
    return {(img_info[2], img_info[3], round(r.x0 / 10), round(r.y0 / 10))
            for r in rects}


def _repeated_image_sizes(doc) -> set[tuple]:
    """Placements of bitmaps that recur across the manual (logos, letterheads).

    A letterhead is the same size AND in the same place on every page. Size
    alone is not enough: OEMs such as Caterpillar export every illustration at
    one standard size, and those are real figures. Matched on size + position
    rather than xref because PDF generators often embed the same logo as a
    separate object on every page. No pixels are decoded, so this stays cheap.
    """
    key = (getattr(doc, "name", ""), len(doc))
    if key in _REPEATED_SIZES_CACHE:
        return _REPEATED_SIZES_CACHE[key]
    pages_with: dict[tuple, int] = {}
    if len(doc) >= 3:
        for page in doc:
            sigs = set()
            for info in page.get_images(full=True):
                sigs |= _image_placements(page, info)
            for sig in sigs:
                pages_with[sig] = pages_with.get(sig, 0) + 1
    threshold = max(3, int(len(doc) * _FIG_REPEAT_SHARE))
    repeated = {s for s, n in pages_with.items() if n >= threshold}
    if len(_REPEATED_SIZES_CACHE) > 8:
        _REPEATED_SIZES_CACHE.clear()
    _REPEATED_SIZES_CACHE[key] = repeated
    return repeated


def _is_decorative_image(page, img_info, repeated_sizes) -> bool:
    """True for logos, header/footer art, strips and icons — not real figures."""
    width, height = img_info[2], img_info[3]
    if min(width, height) < _FIG_MIN_SIDE_PX:
        return True
    if max(width, height) / max(1, min(width, height)) > _FIG_MAX_ASPECT:
        return True
    try:
        rects = page.get_image_rects(img_info[0])
    except Exception:
        rects = []
    page_h = page.rect.height or 1
    page_area = abs(page.rect) or 1
    # A bitmap covering most of the page is a scanned page or a full-page
    # drawing — the same one recurs on every page of a scan, so it must not
    # be mistaken for a repeated letterhead.
    if rects and max(abs(r) for r in rects) / page_area >= 0.5:
        return False
    if _image_placements(page, img_info) & repeated_sizes:
        return True
    if rects and all(r.y1 <= page_h * _FIG_HEADER_BAND
                     or r.y0 >= page_h * _FIG_FOOTER_BAND for r in rects):
        return True
    return False


def _as_step_number(value) -> int:
    """The AI's "after_step" as a positive int; 0 when missing or invalid."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _clean_tables(raw) -> list[dict]:
    """Validate the AI's "tables": every cell a string, rows padded to one width.

    Tables stay text (not pictures) so the engineer can copy and translate
    them in the job plan — the valve settings and valve/item lists of a P&ID.
    """
    tables: list[dict] = []
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, dict):
            continue
        headers = [str(h).strip() for h in (t.get("headers") or []) if h is not None]
        rows = [[("" if c is None else str(c).strip()) for c in r]
                for r in (t.get("rows") or []) if isinstance(r, list) and any(r)]
        if not rows:
            continue
        width = max([len(headers)] + [len(r) for r in rows])
        tables.append({
            "caption": str(t.get("caption", "")).strip(),
            "headers": (headers + [""] * width)[:width] if headers else [],
            "rows": [(r + [""] * width)[:width] for r in rows],
            "after_step": _as_step_number(t.get("after_step")),
        })
    return tables


_CAPTION_FILLER = {"the", "a", "an", "of", "for", "and", "to", "in", "on", "per", "see"}


def _anchor_to_steps(tasks: list, items: list[dict]) -> list[dict]:
    """Place each table / figure after the main step that NAMES it.

    "Set all valves according to – Valve settings during normal operation"
    names Table 1, so the table goes after that step — whatever step number
    the AI gave (its count is off as soon as it adds or splits a step).
    Items no step names keep the AI's number.
    """
    mains = main_step_indices(tasks)
    for item in items:
        words = set(re.findall(r"[a-z0-9]+", str(item.get("caption", "")).lower())) - _CAPTION_FILLER
        if len(words) < 2:
            continue
        for n, idx in enumerate(mains, 1):
            if words <= set(re.findall(r"[a-z0-9]+", str(tasks[idx]).lower())):
                item["after_step"] = n
                break
    return items


def _clean_figure_refs(raw) -> list[dict]:
    """The AI's "figures": [{page, caption, after_step}] with a valid page number."""
    refs: list[dict] = []
    for f in raw if isinstance(raw, list) else []:
        if isinstance(f, dict) and _as_step_number(f.get("page")):
            refs.append({"page": _as_step_number(f.get("page")),
                         "caption": str(f.get("caption", "")).strip(),
                         "after_step": _as_step_number(f.get("after_step"))})
    return refs


def _drawing_rotation(page) -> int:
    """Degrees to turn a page render so its text reads left to right.

    Technical drawings are often laid out sideways on a portrait page (the
    JOWA P&ID is). Text running upward (dir 0,-1) needs +90, downward −90.
    """
    up = down = flat = 0
    try:
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                dx, dy = line.get("dir", (1, 0))
                if abs(dx) >= abs(dy):
                    flat += 1
                elif dy < 0:
                    up += 1
                else:
                    down += 1
    except Exception:
        return 0
    if max(up, down) <= flat:
        return 0
    return 90 if up >= down else -90


def _render_drawing_figure(doc, page_number: int, dpi: int = 150) -> Optional[dict]:
    """Render the drawing on PDF page `page_number` (1-based) as a figure.

    Cropped to the page content (drawn lines, text, pictures) and turned
    upright. Used for the drawings a job refers to (P&ID, general
    arrangement) — those are usually vector line art, which the embedded-image
    pass cannot see.
    """
    idx = page_number - 1
    if doc is None or not (0 <= idx < len(doc)):
        return None
    try:
        page = doc[idx]
        boxes = [d.get("rect") for d in page.get_drawings() if d.get("rect")]
        boxes += [_fitz.Rect(b[:4]) for b in page.get_text("blocks")]
        for info in page.get_images(full=True):
            boxes += list(page.get_image_rects(info[0]))
        content = None
        for r in boxes:
            content = r if content is None else content | r
        clip = page.rect
        if content is not None and not content.is_empty:
            clip = (content + (-6, -6, 6, 6)) & page.rect
        zoom = dpi / 72
        matrix = _fitz.Matrix(zoom, zoom).prerotate(_drawing_rotation(page))
        png = page.get_pixmap(matrix=matrix, clip=clip).tobytes("png")
        return {"b64": base64.b64encode(png).decode(), "ext": "png", "page": page_number}
    except Exception as exc:
        logger.debug("  Drawing render failed for page %d: %s", page_number, exc)
        return None


def _extract_page_images_for_section(filepath: str, source_pages_str: str,
                                     max_images: int = 3, doc=None) -> list[dict]:
    """Extract images from the PDF pages where a PM section was found.

    Strategy (per page):
    1. Try embedded image XObjects (JPEG/PNG bitmaps) — fastest, smallest output.
    2. If a page has no usable embedded images, render the full page using
       _render_page_pixmap() (120 DPI normal, 180 DPI + gamma for scanned pages).
       This captures vector diagrams, annotated schematics, and any other
       non-bitmap content that get_images() misses.

    Returns list of {"b64": base64_string, "ext": "jpeg"|"png"}.
    Falls back to an empty list if PyMuPDF is not installed or extraction fails.

    `doc`: an already-open PyMuPDF document to reuse. This is called once per
    extracted section, and re-opening an 89 MB PDF for each of them is real,
    avoidable I/O.

    Pass 2 is disabled unless AMD_EMBED_PAGE_RENDERS is set: a whole-page render
    is not a figure, and embedding one drops a screenshot of a supplier manual
    page into the generated job plan.
    """
    if not _HAVE_FITZ or not source_pages_str or not CONFIG.embed_figures:
        return []
    page_indices = _parse_source_pages(source_pages_str)
    if not page_indices:
        return []
    results: list[dict] = []
    borrowed = doc is not None
    try:
        if doc is None:
            doc = _fitz.open(filepath)
        repeated_sizes = _repeated_image_sizes(doc)
        for pg_idx in page_indices:
            if len(results) >= max_images or pg_idx >= len(doc):
                break
            page = doc[pg_idx]
            page_added = False
            scanned = _page_is_scanned(page)

            # Pass 1: embedded bitmap XObjects, minus logos and page decoration
            for img_info in page.get_images(full=True):
                if len(results) >= max_images:
                    break
                if _is_decorative_image(page, img_info, repeated_sizes):
                    continue
                try:
                    raw = doc.extract_image(img_info[0])
                    data = raw.get("image", b"")
                    ext  = raw.get("ext", "jpeg")
                    if len(data) > 5_000:
                        results.append({
                            "b64": base64.b64encode(data).decode(),
                            "ext": ext,
                        })
                        page_added = True
                except Exception:
                    pass

            # Pass 2: render the page as a bitmap when no embedded images were
            # found. This captures vector diagrams, but it also captures the
            # whole page — text, headers and all — so it is opt-in.
            if (not page_added and len(results) < max_images
                    and CONFIG.embed_page_renders):
                try:
                    img_bytes = _render_page_pixmap(page, is_scanned=scanned)
                    # Accept rendered pages between 5 KB and 1.5 MB
                    if 5_000 < len(img_bytes) < 1_500_000:
                        results.append({
                            "b64": base64.b64encode(img_bytes).decode(),
                            "ext": "jpeg",
                        })
                        logger.debug(
                            "  Page %d rendered as bitmap (scanned=%s)", pg_idx + 1, scanned
                        )
                except Exception as px_exc:
                    logger.debug("  Pixmap render failed for page %d: %s", pg_idx + 1, px_exc)
    except Exception as exc:
        logger.debug("Section image extraction skipped: %s", exc)
    finally:
        # Only close a document we opened ourselves.
        if doc is not None and not borrowed:
            try:
                doc.close()
            except Exception:
                pass
    return results


# ── Language detection & translation ─────────────────────────────────────────

_NL_MARKERS = frozenset({
    "de", "het", "een", "van", "is", "zijn", "wordt", "niet", "voor",
    "met", "op", "te", "als", "dit", "dat", "bij", "naar", "worden",
})
_DE_MARKERS = frozenset({
    "die", "der", "das", "ein", "und", "ist", "nicht", "für", "mit",
    "auf", "des", "dem", "werden", "bei", "oder",
})

_AZURE_TRANSLATOR_GLOBAL = "https://api.cognitive.microsofttranslator.com"


def _detect_language_heuristic(text: str) -> str:
    """Return ISO 639-1 language code if the text is clearly non-English, else 'en'.

    Uses word-frequency heuristic against common function-word sets.
    """
    sample = text[:6_000].lower()
    words  = re.findall(r"\b[a-z]+\b", sample)
    if not words:
        return "unknown"
    total = len(words)
    en_score = sum(1 for w in words if w in _EN_MARKERS) / total
    if en_score >= 0.025:
        return "en"
    nl_score = sum(1 for w in words if w in _NL_MARKERS) / total
    if nl_score >= 0.02:
        return "nl"
    de_score = sum(1 for w in words if w in _DE_MARKERS) / total
    if de_score >= 0.02:
        return "de"
    return "unknown"


def _azure_translate_chunks(text: str, key: str,
                             endpoint: str = "",
                             source_lang: str = "") -> str:
    """Translate text to English using Azure Cognitive Services Translator.

    Splits at page boundaries to stay within the 50 k-char per request limit.
    Preserves [PAGE N] and [TABLE DATA] markers unchanged.
    """
    base = (endpoint or _AZURE_TRANSLATOR_GLOBAL).rstrip("/")
    url  = f"{base}/translate?api-version=3.0&to=en"
    if source_lang and source_lang not in ("unknown", "en"):
        url += f"&from={source_lang}"

    pages = re.split(r"(?=\[PAGE \d+\])", text)

    def _call(batch: list[str]) -> str:
        """POST one batch of pages to the Translator REST API, return English text."""
        combined = "\n\n".join(batch)
        body = json.dumps([{"text": combined}]).encode("utf-8")
        req  = urllib.request.Request(
            url, data=body,
            headers={
                "Ocp-Apim-Subscription-Key": key,
                "Content-Type": "application/json; charset=utf-8",
            }
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read())
            return result[0]["translations"][0]["text"]

    # Group whole pages into batches of up to ~45k characters (the API limit is
    # 50k). If a batch fails, its original text is kept so nothing is lost.
    CHUNK = 45_000
    translated: list[str] = []
    batch: list[str] = []
    batch_len = 0
    for page in pages:
        if not page.strip():
            translated.append(page)
            continue
        if batch and batch_len + len(page) > CHUNK:
            try:
                translated.append(_call(batch))
            except Exception as e:
                logger.warning("  Translation batch failed: %s — keeping original", e)
                translated.extend(batch)
            batch, batch_len = [], 0
        batch.append(page)
        batch_len += len(page)
    if batch:
        try:
            translated.append(_call(batch))
        except Exception as e:
            logger.warning("  Translation batch failed: %s — keeping original", e)
            translated.extend(batch)

    return "\n\n".join(translated)


# Parsed manuals are memoised per file identity so callers that legitimately ask
# for the same manual twice (e.g. the server pre-scans for scanned-PDF warnings
# before running extraction) do not pay twice for pdfplumber + Docling + OCR.
_MANUAL_CACHE: dict[tuple, ManualText] = {}
_MANUAL_CACHE_LOCK = threading.Lock()
_MANUAL_CACHE_MAX = 4


def extract_manual_text(filepath: str, progress=None,
                        cancel_event=None) -> ManualText:
    """
    Extract all text from a supplier manual (PDF or TXT).
    Falls back to a .txt sidecar file if the PDF has no text layer.
    Sets ManualText.warnings = ["likely_scanned"] when the PDF appears to be a scan.

    progress: optional callable(pages_done, pages_total) for page-level reporting.

    Results are cached in-process per (path, size, mtime); the cache holds at most
    _MANUAL_CACHE_MAX manuals so long-running servers do not grow without bound.
    """
    cache_key = _file_identity(filepath)
    with _MANUAL_CACHE_LOCK:
        hit = _MANUAL_CACHE.get(cache_key)
    if hit is not None:
        logger.debug("  Reusing parsed text for %s", os.path.basename(filepath))
        return hit
    # A cancelled parse raises out of here, so a partial result is never cached.
    parsed = _extract_manual_text_uncached(filepath, progress=progress,
                                           cancel_event=cancel_event)
    with _MANUAL_CACHE_LOCK:
        if len(_MANUAL_CACHE) >= _MANUAL_CACHE_MAX:
            _MANUAL_CACHE.pop(next(iter(_MANUAL_CACHE)), None)
        _MANUAL_CACHE[cache_key] = parsed
    return parsed


def _extract_manual_text_uncached(filepath: str, progress=None,
                                  cancel_event=None) -> ManualText:
    """Do the actual parsing work for extract_manual_text()."""
    filename = os.path.basename(filepath)
    ext = os.path.splitext(filepath)[1].lower()
    logger.info(f"  Extracting text: {filename}")
    warnings: list[str] = []

    if ext == ".txt":
        # Encoding varies with whatever produced the file; never fail on a byte.
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        return ManualText(filename, filepath, 1, text, "txt_file", warnings)

    if not os.path.exists(filepath):
        raise FileNotFoundError(f"Manual not found: {filepath}")

    if ext == ".docx":
        try:
            text, n_pages = _extract_text_docx(filepath)
        except Exception as exc:
            raise ManualReadError(
                filename, "bad_docx",
                f"{filename} could not be read as a Word document ({exc}). "
                "If it is an older .doc file, save it as .docx or PDF first."
            ) from exc
        if not text.strip():
            raise ManualReadError(
                filename, "empty_docx",
                f"{filename} contains no readable text. If its content is images "
                "or embedded objects, export it to PDF and run OCR."
            )
        logger.info("    %d approx. page(s), %d chars via python-docx", n_pages, len(text))
        return ManualText(filename, filepath, n_pages, text, "docx", warnings)

    if ext == ".doc":
        raise ManualReadError(
            filename, "legacy_doc",
            f"{filename} is a legacy Word document. Open it in Word and save it "
            "as .docx or PDF, then upload it again."
        )

    size_mb = os.path.getsize(filepath) / (1024 * 1024)
    if size_mb > 25:
        logger.warning(
            "  %s is %.0f MB. Large manuals are slow to parse on a constrained "
            "host — expect several minutes, and watch worker memory.",
            filename, size_mb,
        )

    # Try pdfplumber
    try:
        text, n_pages = _extract_text_pdfplumber(
            filepath, progress=progress, cancel_event=cancel_event)
        method = "pdfplumber"
        if len(text.strip()) < 200:
            logger.warning("  pdfplumber extracted little text, trying fallback")
            text2, n2 = _extract_text_fallback(filepath)
            if text2:
                text, n_pages, method = text2, n2, "fallback_txt"
    except ExtractionCancelled:
        raise          # a stop request is not a parse failure — do not fall back
    except Exception as e:
        logger.warning(f"  pdfplumber failed ({e}), using fallback")
        text, n_pages = _extract_text_fallback(filepath)
        method = "fallback_txt"

    # Second chance before declaring the manual unreadable: PyMuPDF recovers
    # from damaged cross-reference tables and unusual producers that pdfplumber
    # rejects outright. A slightly malformed supplier PDF should still produce
    # job plans rather than an error.
    if len(text.strip()) < 200:
        mu_text, mu_pages = _extract_text_pymupdf(filepath)
        if len(mu_text.strip()) > len(text.strip()):
            logger.info("  Recovered %d chars with PyMuPDF after pdfplumber returned %d",
                        len(mu_text.strip()), len(text.strip()))
            text, n_pages, method = mu_text, mu_pages, "pymupdf_recovery"

    if not text.strip():
        reason, advice = _diagnose_unreadable_pdf(filepath)
        logger.error("  %s unreadable (%s): %s", filename, reason, advice)
        raise ManualReadError(filename, reason, advice)

    if _is_likely_scanned(text, n_pages):
        logger.warning("  %s appears to be a scanned PDF - attempting OCR...", filename)

        # Preferred route: render the pages and read them with Tesseract. It
        # needs no Ghostscript, no temp PDF and no ocrmypdf, and it returns
        # exactly what this pipeline wants — the text.
        ocr_text = _ocr_with_tesseract(filepath, progress=progress,
                                       cancel_event=cancel_event)
        # Accept OCR whenever it recovered materially more than the text layer
        # held. Re-applying the scanned heuristic here was wrong: it measures
        # words-per-page, so a sparse but perfectly readable page (a diagram
        # sheet, a short schedule) was rejected and thrown away.
        if len(ocr_text.strip()) > max(200, len(text.strip()) * 2):
            text, method = ocr_text, method + "+tesseract"
            n_words = len(re.findall(r"\b\w{3,}\b", text))
            logger.info("  OCR succeeded via Tesseract - %d chars / %d words",
                        len(text), n_words)
            logger.info("    %d pages, %d chars via %s", n_pages, len(text), method)
            return ManualText(filename, filepath, n_pages, text, method, warnings)

        # Fallback: ocrmypdf, if it and Ghostscript happen to be installed.
        ocr_path = _run_ocr(filepath)
        if ocr_path:
            try:
                ocr_text, ocr_pages = _extract_text_pdfplumber(ocr_path)
                if not _is_likely_scanned(ocr_text, ocr_pages):
                    text, n_pages, method = ocr_text, ocr_pages, method + "+ocr"
                    logger.info("  OCR succeeded — %d chars from %d pages", len(text), n_pages)
                else:
                    warnings.append("likely_scanned")
                    logger.warning("  OCR did not improve text yield — PDF may be image-only")
            except Exception as e:
                warnings.append("likely_scanned")
                logger.warning("  Could not re-extract OCR'd PDF: %s", e)
            finally:
                try:
                    os.unlink(ocr_path)
                except OSError:
                    pass
        else:
            warnings.append("likely_scanned")
            if _find_tesseract():
                logger.warning("  OCR ran but recovered no usable text — the scan "
                               "may be too low-resolution or not text at all.")
            else:
                logger.warning(
                    "  OCR unavailable: Tesseract is not installed. Install it "
                    "(Windows: winget install UB-Mannheim.TesseractOCR; "
                    "Linux: apt-get install tesseract-ocr) to read scanned manuals."
                )

    logger.info(f"    {n_pages} pages, {len(text):,} chars via {method}")
    return ManualText(filename, filepath, n_pages, text, method, warnings)


# ── Smart page selection ─────────────────────────────────────────────────────

_PM_KEYWORDS = frozenset({
    # English
    "maintenance", "inspect", "inspection", "replace", "clean", "check",
    "lubricate", "drain", "overhaul", "service", "interval", "hours",
    "daily", "weekly", "monthly", "annually", "procedure", "schedule",
    "preventive", "preventative", "torque", "filter", "oil", "grease",
    "calibrate", "tighten", "running", "operating", "periodic", "every",
    "lube", "flush", "test", "measure", "adjust", "renew", "change",
    # Dutch (NL) — common maintenance terms
    "onderhoud", "inspectie", "vervangen", "reinigen", "controleren",
    "smeren", "aftappen", "revisie", "interval", "periodiek", "regelmatig",
    # German (DE)
    "wartung", "inspektion", "ersetzen", "reinigen", "prüfen", "schmieren",
    "ablassen", "überholung", "intervall", "periodisch", "regelmäßig",
    # French (FR)
    "entretien", "inspection", "remplacer", "nettoyer", "vérifier",
    "lubrifier", "purger", "révision", "intervalle", "périodique",
    # Spanish (ES)
    "mantenimiento", "inspección", "reemplazar", "limpiar", "verificar",
    "lubricar", "purgar", "revisión", "intervalo", "periódico",
})

_EN_MARKERS = frozenset({
    "the", "and", "of", "to", "is", "are", "for", "with", "this",
    "from", "that", "have", "not", "by", "or", "at", "an", "be",
    "as", "it", "do", "if", "in", "on", "we", "a", "must", "should",
})

# Regex that matches common maintenance-section headings across languages.
# A page whose heading matches gets a large scoring boost so it is never
# displaced by high-keyword-density non-PM pages (parts lists, tech specs, etc.).
_SECTION_HEADER_RE = re.compile(
    r"(?im)^[ \t]*(?:\d[\d.]*[ \t]+)?"
    r"(?:maintenance|service\s+schedule|periodic(?:al)?|preventive|preventative|"
    r"lubrication|overhaul|inspection\s+schedule|care\s+and\s+maintenance|"
    r"onderhoud|onderhoudschema|revisie|"       # Dutch
    r"wartung|wartungsplan|inspektion|pflege|"  # German
    r"entretien|r[eé]vision|p[eé]riodique|"    # French
    r"mantenimiento|servicio|revisi[oó]n)\b",   # Spanish
)


def _smart_select_text(full_text: str, max_chars: int = 100_000) -> str:
    """
    If the full text fits within max_chars, return it unchanged.
    Otherwise split into page blocks, score each page by PM-keyword density (English +
    common European language synonyms), English-language presence, and semantic
    section-header detection, then greedily select the highest-value pages up to
    max_chars — keeping the first 3 pages (TOC/intro) always.
    """
    if len(full_text) <= max_chars:
        return full_text

    page_blocks = [b for b in re.split(r"(?=\[PAGE \d+\])", full_text) if b.strip()]

    def _score(text: str) -> tuple[int, int]:
        """(maintenance-keyword hits, English function-word hits) for one page."""
        words = text.lower().split()
        if not words:
            return 0, 0
        pm_hits  = sum(1 for w in words if w in _PM_KEYWORDS)
        eng_hits = sum(1 for w in words if w in _EN_MARKERS)
        # Semantic boost: pages whose headings match a maintenance-section pattern
        # are always preferred over high-keyword-density parts lists or spec tables.
        if _SECTION_HEADER_RE.search(text):
            pm_hits += 15
        return pm_hits, eng_hits

    first_three = [(i, b) for i, b in enumerate(page_blocks[:3])]
    rest_scored = []
    for i, block in enumerate(page_blocks[3:], start=3):
        pm, eng = _score(block)
        rest_scored.append((i, block, pm, eng))

    # Sort rest by PM score descending; pages with no signal at all go last
    rest_scored.sort(key=lambda x: (-(x[2] + x[3]), x[0]))

    selected: list[tuple[int, str]] = list(first_three)
    total = sum(len(b) for _, b in first_three)
    skipped = 0

    for idx, block, pm, eng in rest_scored:
        if pm == 0 and eng == 0:
            skipped += 1
            continue
        if total + len(block) > max_chars:
            skipped += 1
            continue
        selected.append((idx, block))
        total += len(block)

    selected.sort(key=lambda x: x[0])
    result = "\n\n".join(b for _, b in selected)
    if skipped:
        result += f"\n\n[NOTE: {skipped} pages omitted — PM-relevant pages were prioritised]"
    return result


# ── Text pre-processing helpers (applied to selected text before LLM call) ───

_STEP_LINE_RE = re.compile(r"^([ \t]*)(\d+|[a-z])\.\s+(.+)$", re.MULTILINE)

_SECTION_HEADING_RE = re.compile(
    r"^[ \t]*(\d+(?:\.\d+){0,3})\s+([A-Z][A-Za-z0-9 \-/&]{3,60})\s*$",
    re.MULTILINE,
)


def _tag_numbered_lists(text: str) -> str:
    """Annotate numbered/lettered procedure steps with [STEP N] tags.

    Only converts lines that are part of a sequence of two or more consecutive
    numbered items, so isolated section numbers like "1. Introduction" are not
    mis-tagged as procedure steps.

    Example:
      "1. Unscrew the valve"  →  "[STEP 1] Unscrew the valve"
      "2. Allow to drain"     →  "[STEP 2] Allow to drain"
    """
    lines = text.split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        m = _STEP_LINE_RE.match(line)
        if m:
            prev_is_step = (i > 0 and _STEP_LINE_RE.match(lines[i - 1]))
            next_is_step = (i < len(lines) - 1 and _STEP_LINE_RE.match(lines[i + 1]))
            if prev_is_step or next_is_step:
                out.append(f"{m.group(1)}[STEP {m.group(2)}] {m.group(3)}")
                continue
        out.append(line)
    return "\n".join(out)


def _annotate_section_hierarchy(text: str) -> str:
    """Prepend each page block with its current section breadcrumb.

    Detects numbered section headings (e.g. "5.2 Maintenance Schedule") and
    inserts a [SECTION: ...] line after each [PAGE N] marker so the LLM knows
    which equipment type and procedure context it is reading from.

    Example annotation:
      [PAGE 12]
      [SECTION: 5 Maintenance > 5.2 Maintenance Schedule]
      ...page content...

    This prevents the model from assigning separator procedures to the pump or
    conflating sub-procedures from different equipment sections.
    """
    page_blocks = [b for b in re.split(r"(?=\[PAGE \d+\])", text) if b]
    section_path: list[tuple[str, str]] = []   # [(num, title), ...]
    result: list[str] = []

    for block in page_blocks:
        for m in _SECTION_HEADING_RE.finditer(block):
            num, title = m.group(1), m.group(2).strip()
            depth = num.count(".") + 1
            # Drop any path entries at the same depth or deeper
            section_path = [(n, t) for n, t in section_path
                            if n.count(".") + 1 < depth]
            section_path.append((num, title))

        if section_path:
            crumb = " > ".join(f"{n} {t}" for n, t in section_path[-3:])
            block = re.sub(
                r"(\[PAGE \d+\])",
                lambda mobj: f"{mobj.group(1)}\n[SECTION: {crumb}]",
                block,
                count=1,
            )

        result.append(block)

    return "".join(result)


# ── Two-pass extraction helpers ───────────────────────────────────────────────

def _build_triage_text(full_text: str) -> str:
    """Build a compact page-header summary for the triage pass.

    For each page keeps the [PAGE N] marker and the first 3 non-empty lines
    (which normally contain section headings). The result is ~10–20x smaller
    than the full text so the triage call is very cheap.
    """
    page_blocks = [b for b in re.split(r"(?=\[PAGE \d+\])", full_text) if b.strip()]
    parts = []
    for block in page_blocks:
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        parts.append("\n".join(lines[:4]))
    return "\n".join(parts)


def _call_triage(client, deployment: str, triage_text: str) -> list[str]:
    """Lightweight single-shot call to identify which pages contain PM content.

    Sends only page headers (built by _build_triage_text) and asks the model
    to return the page numbers that contain maintenance procedures or schedules.
    Returns a list of page-number strings (e.g. ["5", "6", "12"]).
    Returns [] on any error so callers always fall back gracefully.
    """
    prompt = (
        "Below are the first lines from each page of a supplier manual.\n"
        "List ONLY the page numbers that contain preventive maintenance procedures, "
        "service schedules, maintenance intervals, or lubrication requirements.\n"
        'Return JSON exactly: {"pm_pages": ["5","6","7"]}\n\n'
        + triage_text[:20_000]   # cap at 20k chars — enough for 300+ pages
    )
    try:
        USAGE.check_budget()
        response = _create_completion(
            client, deployment,
            messages=[
                {"role": "system",
                 "content": "You are a technical document analyst. Return only valid JSON."},
                {"role": "user", "content": prompt},
            ],
            max_completion_tokens=512,
            response_format={"type": "json_object"},
        )
        _record_usage(response)
        raw = response.choices[0].message.content or ""
        data = json.loads(raw)
        pages = data.get("pm_pages", [])
        if isinstance(pages, list):
            return [str(p) for p in pages if str(p).strip().isdigit()]
    except Exception as exc:
        logger.debug("Triage call failed: %s", exc)
    return []


def _select_pages_by_numbers(full_text: str, page_numbers: list[str],
                              max_chars: int = 100_000) -> str:
    """Extract specific pages from full_text by page number.

    Always includes the first 3 pages (TOC/intro), then appends triage-identified
    pages in document order until max_chars is reached.
    """
    all_blocks = [b for b in re.split(r"(?=\[PAGE \d+\])", full_text) if b.strip()]

    def _page_num(block: str) -> str:
        m = re.match(r"\[PAGE (\d+)\]", block.strip())
        return m.group(1) if m else ""

    target = set(page_numbers)
    selected: list[str] = []
    total = 0

    for block in all_blocks[:3]:
        selected.append(block)
        total += len(block)

    for block in all_blocks[3:]:
        if _page_num(block) in target and total + len(block) <= max_chars:
            selected.append(block)
            total += len(block)

    return "\n\n".join(selected)


_TRIAGE_CHUNK_CHARS = 18_000     # stays inside the 20k cap _call_triage applies


def _split_triage_chunks(triage_text: str,
                         chunk_chars: int = _TRIAGE_CHUNK_CHARS) -> list[str]:
    """Split the page-header summary into chunks on page boundaries."""
    blocks = [b for b in re.split(r"(?=\[PAGE \d+\])", triage_text) if b.strip()]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for block in blocks:
        if current and size + len(block) > chunk_chars:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(block)
        size += len(block)
    if current:
        chunks.append("\n".join(current))
    return chunks


def _call_triage_all_pages(client, deployment: str, triage_text: str,
                           max_chunks: Optional[int] = None) -> list[str]:
    """Triage the WHOLE document, not just its first 20 000 characters.

    _call_triage truncates its input, so on a large manual the mechanism meant to
    locate the maintenance pages could only ever see the opening few per cent of
    the document — measured at 64 of 1200 pages. Splitting the header summary and
    triaging each chunk restores full coverage; chunks run concurrently so the
    wall-clock cost is roughly one call.

    When a document is so large that it exceeds max_chunks, the chunks with the
    highest PM-keyword density are triaged first and the rest are reported as
    skipped rather than silently ignored.
    """
    if max_chunks is None:
        max_chunks = CONFIG.max_triage_chunks
    chunks = _split_triage_chunks(triage_text)
    if len(chunks) <= 1:
        return _call_triage(client, deployment, triage_text)

    # Free pre-filter: a stretch of pages whose headings contain no maintenance
    # vocabulary at all — parts lists, dimension tables, wiring schedules — will
    # not yield PM procedures, so there is no reason to pay a model to say so.
    def _pm_density(text: str) -> int:
        words = text.lower().split()
        return sum(1 for w in words if w in _PM_KEYWORDS)

    dense = [c for c in chunks if _pm_density(c) > 0]
    if dense and len(dense) < len(chunks):
        logger.info(
            "  Triage: %d of %d chunk(s) contain no maintenance vocabulary — "
            "skipped locally, saving %d model call(s)",
            len(chunks) - len(dense), len(chunks), len(chunks) - len(dense),
        )
        chunks = dense

    if len(chunks) > max_chunks:
        ranked = sorted(range(len(chunks)), key=lambda i: -_pm_density(chunks[i]))
        keep = sorted(ranked[:max_chunks])
        logger.info(
            "  Triage: %d chunks exceed the %d-chunk budget — triaging the %d "
            "most maintenance-dense; %d chunk(s) skipped.",
            len(chunks), max_chunks, len(keep), len(chunks) - len(keep),
        )
        chunks = [chunks[i] for i in keep]

    pages: set[str] = set()
    workers = max(1, min(CONFIG.max_workers, len(chunks)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(
                lambda c: _call_triage(client, deployment, c), chunks):
            pages.update(result or [])

    ordered = sorted(pages, key=lambda p: int(p) if p.isdigit() else 0)
    logger.info("  Triage: %d chunk(s) → %d PM page(s) identified",
                len(chunks), len(ordered))
    return ordered


def _page_blocks(full_text: str) -> list[tuple[str, str]]:
    """Split source text into (page_number, block) pairs in document order."""
    out: list[tuple[str, str]] = []
    for block in re.split(r"(?=\[PAGE \d+\])", full_text):
        if not block.strip():
            continue
        m = re.match(r"\[PAGE (\d+)\]", block.strip())
        out.append((m.group(1) if m else "", block))
    return out


_CHUNK_OVERLAP_PAGES = 1


def _pack_pages_into_chunks(blocks: list[tuple[str, str]],
                            max_chars: int,
                            overlap_pages: int = _CHUNK_OVERLAP_PAGES) -> list[str]:
    """Pack page blocks into chunks that each stay within the per-call budget.

    Consecutive chunks overlap by `overlap_pages` pages. A maintenance procedure
    that straddles a chunk boundary would otherwise be cut in half — the model
    would see its opening steps in one pass and its closing steps in another, and
    produce two incomplete jobs instead of one. The duplicate that the overlap can
    produce is cheap to remove afterwards (_dedup_sections keeps the fuller of two
    matching procedures); a bisected procedure is not recoverable.
    """
    chunks: list[str] = []
    current: list[tuple[str, str]] = []
    size = 0
    for entry in blocks:
        block = entry[1]
        # A single page larger than the budget still has to go somewhere.
        if current and size + len(block) > max_chars:
            chunks.append("\n\n".join(b for _, b in current))
            # Carry the trailing page(s) into the next chunk for continuity.
            carry = current[-overlap_pages:] if overlap_pages > 0 else []
            current = list(carry)
            size = sum(len(b) for _, b in current)
        current.append(entry)
        size += len(block)
    if current:
        chunks.append("\n\n".join(b for _, b in current))
    return chunks


def _select_text_chunks(full_text: str, client, deployment: str,
                        max_chars: int = 100_000,
                        max_chunks: Optional[int] = None) -> list[str]:
    """Return the text passes to extract from, in document order.

    A manual that fits the per-call budget yields exactly one chunk, so small
    documents cost precisely what they cost before.

    A larger manual previously had everything beyond the first ~100k characters
    of selected text silently discarded. Its maintenance pages are now spread
    across up to `max_chunks` passes instead. That is a real multiplier on spend,
    so the cap is hard, the choice is logged, and when there is more PM content
    than budget the densest pages win rather than merely the earliest.
    """
    if max_chunks is None:
        max_chunks = CONFIG.max_extraction_chunks
    max_chunks = max(1, max_chunks)

    if len(full_text) <= max_chars:
        return [full_text]

    pm_pages = _call_triage_all_pages(client, deployment, _build_triage_text(full_text))
    if not pm_pages:
        logger.info("  Two-pass triage returned no pages — falling back to keyword scoring")
        return [_smart_select_text(full_text, max_chars)]

    wanted = set(pm_pages)
    blocks = _page_blocks(full_text)
    # Always keep the opening pages: they carry the TOC and equipment identity.
    selected = [(n, b) for i, (n, b) in enumerate(blocks) if i < 3 or n in wanted]

    chunks = _pack_pages_into_chunks(selected, max_chars)
    total_chunks = len(chunks)

    if total_chunks == 1:
        logger.info("  Two-pass: %d PM page(s) fit in a single pass (%d chars)",
                    len(pm_pages), len(chunks[0]))
        return chunks

    if total_chunks > max_chunks:
        def _density(text: str) -> int:
            words = text.lower().split()
            return sum(1 for w in words if w in _PM_KEYWORDS)
        ranked = sorted(range(total_chunks), key=lambda i: -_density(chunks[i]))
        keep = sorted(ranked[:max_chunks])
        dropped = total_chunks - len(keep)
        logger.warning(
            "  Cost cap: %d PM page(s) need %d extraction pass(es) but the limit "
            "is %d. Extracting the %d most maintenance-dense pass(es); %d pass(es) "
            "(~%d pages) NOT extracted. Raise AMD_MAX_EXTRACTION_CHUNKS to cover "
            "the whole manual at proportionally higher cost.",
            len(pm_pages), total_chunks, max_chunks, len(keep), dropped,
            sum(chunks[i].count("[PAGE ") for i in range(total_chunks) if i not in keep),
        )
        chunks = [chunks[i] for i in keep]

    logger.info(
        "  Two-pass: %d PM page(s) → %d extraction pass(es), %s chars total",
        len(pm_pages), len(chunks), f"{sum(len(c) for c in chunks):,}",
    )
    return chunks


def _select_text_two_pass(full_text: str, client, deployment: str,
                           max_chars: int = 100_000) -> str:
    """Select text from a large manual using a two-pass strategy.

    Pass 1 (triage): sends only page headers to the model and gets back the page
    numbers that contain PM content — cheap call, covers the whole document.
    Pass 2 (focused): extracts only those pages up to max_chars.
    Falls back to _smart_select_text if triage fails or returns nothing.
    """
    triage_text = _build_triage_text(full_text)
    pm_pages = _call_triage_all_pages(client, deployment, triage_text)

    if pm_pages:
        selected = _select_pages_by_numbers(full_text, pm_pages, max_chars)
        if len(selected) > 500:
            omitted_chars = len(full_text) - len(selected)
            if omitted_chars > 0:
                selected += (
                    f"\n\n[NOTE: Two-pass triage identified {len(pm_pages)} PM page(s); "
                    f"{omitted_chars:,} chars from non-PM pages omitted]"
                )
            logger.info(
                "  Two-pass: triage found %d PM page(s) → %d chars selected",
                len(pm_pages), len(selected),
            )
            return selected

    logger.info("  Two-pass triage returned no pages — falling back to keyword scoring")
    return _smart_select_text(full_text, max_chars)


# ── Claude AI extraction ─────────────────────────────────────────────────────
# (Historical name — these are the Azure OpenAI calls.)
#
# SYSTEM_PROMPT is used only by extract_pm_sections() (component-list mode).
# The web UI uses SYSTEM_PROMPT_AUTO further down. Both have the Damen
# guidelines from agent/guidelines.py appended before being sent.

SYSTEM_PROMPT = """You are a senior marine maintenance engineer at Damen Shipyards with 20 years of experience.
You analyse supplier technical manuals and extract structured preventive maintenance (PM) data.

LANGUAGE — CRITICAL RULE:
ALL output fields must be written in ENGLISH, without exception.
The supplier manual may be written in Dutch, German, Norwegian, French, Spanish, or any other language.
Regardless of the source language:
  - Translate ALL extracted content to English: titles, procedure steps, safety notes, cautions,
    notes, spare parts descriptions, tools, recommendations, clarifications.
  - The "source_manual" field stays as-is (do not translate filenames or paths).
  - The "raw_excerpt" may contain the original-language text (it is a verbatim copy for traceability only).
  - Every other field MUST be in English.
  - If a term has a recognised English equivalent (e.g. Dutch "oliefilter" → "oil filter"), use it.
  - If a term is a proper name or OEM product designation, keep it as-is.
The final job plan is used by English-speaking maintenance crews aboard Damen vessels.

TASK:
Given a supplier manual excerpt and a list of vessel components, identify ALL preventive maintenance
sections that apply to those components. Extract detailed, actionable task lists.

RULES:
- Be exhaustive: capture every maintenance interval mentioned (daily, weekly, 250h, 500h, 1000h, annually, etc.)
- Intervals and procedure steps are frequently inside TABLE DATA blocks — always check those.
- Preserve exact task wording from the manual; do not paraphrase or omit tasks — but translate to English.
- If a procedure is laid out as a table, treat each row as one task step.
- If the manual does not mention a component, do NOT invent PM tasks.
- Return ONLY valid JSON — no markdown fences, no preamble, no commentary.

JOB COUNTING RULES:
- One primary recurring action at one interval = ONE job.
- The SAME sentence giving one task two frequencies (e.g. "periodically and after each cycle") →
  ONE job at the most frequent interval. This applies ONLY to that wording — see the next rule.
- Every interval listed in a maintenance schedule or table is its own job. Never fold a longer
  interval into a shorter one. Overhaul / long-life intervals (3000, 6000, 12000 h and similar)
  are separate jobs too, even though they occur rarely.
- A table giving several products or variants each with their own service interval and required
  maintenance (e.g. a coolant table: Cat ELC change at 12000 h, add extender at 6000 h; EC-1
  change at 6000 h, add extender at 3000 h; DEAC change at 3000 h, add SCA ...) → ONE job per row
  AND per required-maintenance action, with the product or variant named in the title.
- Do NOT combine separate jobs yourself; the Damen engineer combines jobs in the review screen.
- Conditional supplementary tasks ("if oil compressor → wash"; "if oil-free → check thickness") go
  in "damen_recommendation" of the primary job, NOT as separate jobs.
- Genuinely different procedures at different intervals are separate jobs.

INTERVAL — map to one of these Maximo formats exactly:
  '1 Day(s)', '2 Day(s)', '7 Day(s)', '14 Day(s)',
  '1 Month(s)', '3 Month(s)', '6 Month(s)', '1 Year(s)', '2 Year(s)',
  'Every 250 running hours', 'Every 500 running hours', 'Every 1000 running hours',
  'Every 2000 running hours', 'Every 3000 running hours', 'Every 4000 running hours',
  'Every 6000 running hours', 'Every 12000 running hours'
  Any 'N Day(s)', 'N Month(s)', 'N Year(s)' is also valid, e.g. '4 Month(s)'.
  "X times per year" → every 12/X months, shortest end of a range ("2-3 times per year" → '4 Month(s)')
  "N hours or M years, whichever comes first" → the running-hours value; put the calendar part in "notes"
  "as required" / "on condition" / no interval → "As Required"
  "daily" / "after each use" / "after each operating cycle" /
  "at the end of every operating cycle" / "end of every operating cycle" → "1 Day(s)"
  Initial/first-time tasks → literal phrasing e.g. "First 50 running hours"

DURATION — only fill "estimated_duration" when the manual explicitly states a time.
  If the manual gives no duration, output "".  Never estimate from step count.

OUTPUT FORMAT — a JSON array of objects, each with these exact keys:
{
  "component_tag": "string — the tag number from the provided component list (e.g. ME-01)",
  "component_name": "string — full component name",
  "supplier": "string — supplier/manufacturer name from manual",
  "source_manual": "string — PDF filename",
  "section_title": "string — exact section/chapter heading from manual",
  "interval": "string — Maximo interval from the allowed list above",
  "tasks": ["array of strings — individual task steps, verbatim from manual; table rows count as steps"],
  "safety_notes": "string — job-specific warnings beyond the DAMEN General Warning (or empty string)",
  "cautions": "string — cautions about risk of damage to equipment or surroundings (or empty string)",
  "notes": "string — important informational notes not part of warnings or procedure (or empty string)",
  "tools_required": "string — special tools required (or empty string)",
  "estimated_duration": "string — explicit duration stated in manual, or empty string",
  "work_type": "string — PM for preventive maintenance, CERT for certification, IN for inspection",
  "damen_recommendation": "string — Damen best-practice addition when OEM manual is vague (or empty string)",
  "spare_parts": [{"description": "part description", "quantity": "quantity string"}],
  "source_pages": "string — page number(s) in the PDF where this section was found. Use the [PAGE N] markers in the text. Examples: '23', '23-25', '12, 47'. Empty string if not determinable.",
  "raw_excerpt": "string — the raw text passage from which this was extracted (first 300 chars)",
  "field_source_quotes": {
    "interval": "verbatim heading, title or sentence from the manual that states the maintenance interval — copy word-for-word, do NOT translate, 100 chars max",
    "tasks": "verbatim sentence(s) from the manual that introduce or describe the procedure — copy word-for-word, do NOT translate, 200 chars max",
    "safety_notes": "verbatim warning sentence(s) from the manual — original language, 150 chars max, or omit key if empty",
    "cautions": "verbatim caution sentence(s) from the manual — original language, 150 chars max, or omit key if empty",
    "notes": "verbatim note sentence(s) from the manual — original language, 150 chars max, or omit key if empty",
    "tools_required": "verbatim sentence(s) from the manual listing required tools — original language, 150 chars max, or omit key if empty",
    "spare_parts": "verbatim sentence(s) from the manual listing spare parts or part numbers — original language, 150 chars max, or omit key if empty"
  }
}

If multiple intervals are found for the same component, return ONE object per interval.
If NO relevant PM sections are found for a component, omit that component entirely from the output.
"""


def _build_user_prompt(manual: ManualText, components: list,
                       selected_text: str = "") -> str:
    """Build the prompt sent to Claude for a single manual."""
    comp_list = "\n".join(
        f"  - Tag: {c.tag_number} | Name: {c.component_name} | Supplier: {c.supplier}"
        for c in components
    )

    text = selected_text or _smart_select_text(manual.full_text)
    text = _tag_numbered_lists(text)
    text = _annotate_section_hierarchy(text)

    return f"""VESSEL COMPONENTS TO MATCH:
{comp_list}

SUPPLIER MANUAL: {manual.filename}
{'-'*60}
{text}
{'-'*60}

Extract ALL preventive maintenance sections from this manual that apply to the components listed above.
Maintenance intervals and procedure steps are often found inside TABLE DATA blocks — check those carefully.
Return a JSON array as specified."""


def _make_client(api_key: str, endpoint: str) -> OpenAI:
    """Create the OpenAI SDK client pointed at the Azure endpoint.

    AZURE_OPENAI_ENDPOINT must be the OpenAI-compatible base URL (ending in
    /openai/v1), because the plain OpenAI client is used, not AzureOpenAI.
    """
    return OpenAI(
        api_key=api_key,
        base_url=endpoint,
    )


def _call_with_retry(client: OpenAI, messages: list,
                     deployment: str,
                     max_retries: int = 3,
                     system_prompt: str = SYSTEM_PROMPT,
                     images_b64: Optional[list[str]] = None,
                     table_images_b64: Optional[list[str]] = None,
                     json_mode: bool = True,
                     out_meta: Optional[dict] = None) -> str:
    """Call Azure OpenAI with exponential backoff retry.

    images_b64: diagram/figure images included at detail=low for context.
    table_images_b64: page renders of complex tables that Docling missed,
        included at detail=high so GPT-4.1 can read interval columns accurately.

    When json_mode is True, the API is asked for a JSON object response
    (`response_format={"type": "json_object"}`) and the model is instructed to
    return `{"jobs": [ ... ]}`, which eliminates markdown-fence/preamble
    scraping and the silent job drops it caused.

    Raises CostLimitExceeded (before issuing the call) if the configured budget
    has already been reached.
    """
    USAGE.check_budget()

    sys_prompt = system_prompt
    if json_mode:
        sys_prompt += (
            "\n\nRESPONSE FORMAT OVERRIDE: Respond with a SINGLE valid JSON object with "
            'exactly two top-level keys: "pre_analysis" (string — your reasoning trace) '
            'and "jobs" (array — the extracted PM job objects). '
            "Do not wrap the response in markdown fences or add any commentary. If there "
            'is no PM content, return {"pre_analysis": "No PM content found.", "jobs": []}.'
        )

    msgs = list(messages)
    if (images_b64 or table_images_b64) and msgs and msgs[-1]["role"] == "user":
        text_content = msgs[-1]["content"]
        vision_content: list[dict] = [{"type": "text", "text": text_content}]

        # Table pages first at high detail — GPT-4.1 gets 2048×2048 tile resolution
        # for reading interval columns in complex multi-column maintenance schedules.
        if table_images_b64:
            vision_content.append({
                "type": "text",
                "text": "[TABLE PAGES: The following image(s) show maintenance schedule tables. Read interval columns and task descriptions carefully from these pages.]",
            })
            for b64 in table_images_b64[:3]:
                vision_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"},
                })

        # Diagram / figure images at low detail for visual context
        if images_b64:
            for b64 in images_b64[:6]:
                vision_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "low"},
                })

        msgs[-1] = {"role": "user", "content": vision_content}
        n_table = len(table_images_b64 or [])
        n_diag = len(images_b64 or [])
        logger.info("  Sending %d image(s) to AI (%d table-vision high-detail, %d diagram low-detail)",
                    n_table + n_diag, n_table, n_diag)

    full_messages = [{"role": "system", "content": sys_prompt}] + msgs
    # Retry loop: rate limits (HTTP 429) wait 5s, 10s, 20s; other API errors
    # wait 1s, 2s and re-raise on the final attempt.
    for attempt in range(max_retries):
        try:
            kwargs = dict(
                messages=full_messages,
                max_completion_tokens=CONFIG.max_completion_tokens,
            )
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            # Request logprobs when the caller wants feature-vector telemetry.
            # Reasoning deployments reject it; _create_completion learns that
            # once and keeps json_mode, which a blanket retry used to discard.
            if out_meta is not None:
                kwargs["logprobs"] = True
                kwargs["top_logprobs"] = 3
            response = _create_completion(client, deployment, **kwargs)
            u = response.usage
            logger.info(f"  Tokens - prompt: {u.prompt_tokens}, "
                        f"completion: {u.completion_tokens}, total: {u.total_tokens}")
            # A truncated response parses to zero jobs and the run then reports
            # "no maintenance content found", which sends the engineer looking
            # at the manual instead of at the token ceiling. Reasoning models
            # spend part of this budget on reasoning, so the ceiling binds
            # sooner than the visible output length suggests.
            if getattr(response.choices[0], "finish_reason", "") == "length":
                logger.warning(
                    "  Response hit the %d-token ceiling and was truncated - "
                    "jobs will be lost. Raise AZURE_OPENAI_MAX_TOKENS.",
                    CONFIG.max_completion_tokens)
                if out_meta is not None:
                    out_meta["truncated"] = True
            USAGE.add(u.prompt_tokens, u.completion_tokens, u.total_tokens)
            # Populate logprob entropy in out_meta when available.
            if out_meta is not None:
                out_meta["logprob_entropy"] = _extract_logprob_entropy(response)
            return response.choices[0].message.content
        except openai.RateLimitError:
            wait = 2 ** attempt * 5
            logger.warning(f"Rate limited. Waiting {wait}s...")
            time.sleep(wait)
        except openai.APIError as e:
            if attempt == max_retries - 1:
                raise
            logger.warning(f"API error (attempt {attempt+1}): {e}")
            time.sleep(2 ** attempt)
    raise RuntimeError("Max retries exceeded for Azure OpenAI call")


def _parse_claude_response(raw: str, manual_filename: str) -> list[dict]:
    """Parse the list of job dicts from a model response.

    Robust to three response shapes:
      1. a JSON object {"jobs": [ ... ]}  (structured json_mode output)
      2. a bare JSON array [ ... ]        (legacy)
      3. an object whose first list-valued field holds the jobs
    Falls back to bracket extraction only as a last resort.
    """
    if not raw or not raw.strip():
        logger.error(f"Empty response for {manual_filename}")
        return []

    cleaned = re.sub(r"```(?:json)?\s*", "", raw).strip().rstrip("`").strip()

    # Primary path: parse the whole thing as JSON.
    try:
        data = json.loads(cleaned)
        # Log reasoning trace when present (Feature 1: in-writing hybrid reasoning)
        if isinstance(data, dict) and "pre_analysis" in data:
            logger.info("  [Reasoning] %s", str(data["pre_analysis"])[:300])
        return _coerce_job_list(data)
    except json.JSONDecodeError:
        pass

    # Last resort: locate an array or object substring and retry.
    for opener, closer in (("[", "]"), ("{", "}")):
        start, end = cleaned.find(opener), cleaned.rfind(closer)
        if start != -1 and end != -1 and end > start:
            try:
                data = json.loads(cleaned[start:end + 1])
                return _coerce_job_list(data)
            except json.JSONDecodeError:
                continue

    logger.error(f"Could not parse JSON from model response for {manual_filename}")
    logger.debug(f"Raw response (first 500): {raw[:500]}")
    return []


_JOB_REQUIRED_FIELDS = ("title", "tasks", "interval")
_JOB_FIELD_RULES: dict[str, dict] = {
    "tasks":      {"type": list,  "min_items": 1},
    "interval":   {"type": str,   "min_length": 1},
    "title":      {"type": str,   "min_length": 3},
    "confidence": {"type": (int, float), "min": 0.0, "max": 1.0},
}


def _type_label(expected) -> str:
    """Human-readable name for a rule's expected type (may be a tuple of types)."""
    if isinstance(expected, tuple):
        return " or ".join(t.__name__ for t in expected)
    return expected.__name__


def _validate_job_dict(job: dict) -> list[str]:
    """Return a list of validation error messages for a single job dict.

    An empty list means the job is valid. Used by _extract_with_retry to decide
    whether to re-prompt the model with specific correction instructions.

    Never raises: a malformed job dict must produce validation errors, not an
    exception, or one bad job would abort the whole manual's extraction.
    """
    errors: list[str] = []
    for name in _JOB_REQUIRED_FIELDS:
        if name not in job:
            errors.append(f"missing required field '{name}'")

    for name, rules in _JOB_FIELD_RULES.items():
        if name not in job:
            continue
        val = job[name]
        if not isinstance(val, rules["type"]):
            errors.append(
                f"field '{name}' must be {_type_label(rules['type'])}, "
                f"got {type(val).__name__}"
            )
            continue
        if "min_items" in rules and isinstance(val, list) and len(val) < rules["min_items"]:
            errors.append(f"field '{name}' must have >= {rules['min_items']} items")
        if "min_length" in rules and isinstance(val, str) and len(val.strip()) < rules["min_length"]:
            errors.append(f"field '{name}' is too short (min {rules['min_length']} chars)")
        if "min" in rules and isinstance(val, (int, float)) and val < rules["min"]:
            errors.append(f"field '{name}' must be >= {rules['min']}")
        if "max" in rules and isinstance(val, (int, float)) and val > rules["max"]:
            errors.append(f"field '{name}' must be <= {rules['max']}")

    if "tasks" in job and isinstance(job["tasks"], list):
        short_tasks = [t for t in job["tasks"] if isinstance(t, str) and len(t.strip()) < 5]
        if short_tasks:
            errors.append(f"{len(short_tasks)} task(s) are too short (< 5 chars)")

    return errors


def _build_correction_prompt(jobs: list[dict],
                             all_errors: list[tuple[int, list[str]]],
                             manual_name: str = "") -> str:
    """Build a compact correction prompt containing only the invalid jobs.

    This used to prepend the entire original prompt — i.e. up to 100 000
    characters of manual text — so fixing one mistyped field cost as much as the
    whole extraction again. The validation errors are structural (missing key,
    wrong type, too short), and each job carries its own `raw_excerpt`, so the
    model has everything it needs to repair them without re-reading the manual.
    """
    blocks = []
    for job_idx, errs in all_errors:
        job = jobs[job_idx] if 0 <= job_idx < len(jobs) else {}
        payload = dict(job)
        payload["job_index"] = job_idx
        blocks.append(
            f"--- job_index {job_idx} ---\n"
            f"PROBLEMS: " + "; ".join(errs) + "\n"
            f"CURRENT VALUE:\n{json.dumps(payload, ensure_ascii=False)[:4000]}"
        )

    return (
        "Some extracted PM jobs failed validation"
        + (f" for {manual_name}" if manual_name else "")
        + ". Repair ONLY the jobs listed below, using the source text quoted in "
        "each job's own 'raw_excerpt'. Do not invent new jobs and do not drop "
        "any of these.\n\n"
        + "\n\n".join(blocks)
        + '\n\nReturn a JSON object: {"jobs": [ ... ]} containing exactly these '
        'jobs, corrected, each keeping its "job_index" field so it can be '
        "matched back."
    )


def _merge_corrected_jobs(original: list[dict], corrected: list[dict],
                          repaired_indices: list[int]) -> list[dict]:
    """Splice repaired jobs back into the original list by job_index.

    The retry response covers only the invalid jobs, so replacing the whole list
    with it would discard every job that had validated correctly.
    """
    merged = list(original)
    unmatched: list[dict] = []
    for job in corrected:
        idx = job.get("job_index")
        if isinstance(idx, int) and 0 <= idx < len(merged):
            job.pop("job_index", None)
            merged[idx] = job
        else:
            unmatched.append(job)

    # Model dropped the index: fall back to positional pairing with the jobs we
    # asked it to repair, which is the order they were sent in.
    if unmatched and len(unmatched) == len(repaired_indices):
        for idx, job in zip(repaired_indices, unmatched):
            job.pop("job_index", None)
            merged[idx] = job
    elif unmatched:
        logger.warning("  Retry returned %d job(s) that could not be matched back",
                       len(unmatched))
    return merged


def _coerce_job_list(data) -> list[dict]:
    """Normalise a parsed JSON value into a list of job dicts."""
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        jobs = data.get("jobs")
        if isinstance(jobs, list):
            return [d for d in jobs if isinstance(d, dict)]
        # Fall back to the first list-of-dicts value in the object.
        for v in data.values():
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                return [d for d in v if isinstance(d, dict)]
        # A single job object with no wrapper.
        if any(k in data for k in ("title", "tasks", "interval", "component_name")):
            return [data]
    return []


# ── Manual extraction cache ──────────────────────────────────────────────────
# Caches the raw model response per (file content, deployment, prompt) so that
# re-running a batch after fixing one manual does not re-pay for the others.
#
# Files live in CONFIG.cache_dir (default .cache/amd/), one small JSON file per
# AI response. Any change to the manual, the prompt (including the guidelines
# text or gold examples) or the deployment produces a new key, so stale
# answers are never reused. To force fresh AI calls, delete .cache/amd/ or set
# AMD_CACHE_ENABLED=false. Bump _CACHE_VERSION to invalidate every entry.
_CACHE_VERSION = "v2-jsonmode"


def _file_sha256(path: str) -> str:
    """SHA-256 of a file's bytes, read in 1 MB blocks so large PDFs are not
    loaded into memory at once."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _cache_key(file_hash: str, deployment: str, prompt_hash: str) -> str:
    """Combine everything that affects the AI's answer into one short key."""
    raw = f"{_CACHE_VERSION}|{deployment}|{file_hash}|{prompt_hash}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _cache_path(key: str) -> str:
    """Path of the cache file for `key` (creates the cache folder if needed)."""
    os.makedirs(CONFIG.cache_dir, exist_ok=True)
    return os.path.join(CONFIG.cache_dir, f"{key}.json")


def _cache_get(key: str) -> Optional[str]:
    """Return the cached raw AI response for `key`, or None on miss / disabled."""
    if not CONFIG.cache_enabled:
        return None
    p = _cache_path(key)
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f).get("raw")
        except Exception:
            return None
    return None


def _cache_put(key: str, raw: str) -> None:
    """Store a raw AI response under `key`. Best-effort: failures are ignored."""
    if not CONFIG.cache_enabled:
        return
    try:
        with open(_cache_path(key), "w", encoding="utf-8") as f:
            json.dump({"raw": raw}, f)
    except Exception as e:  # pragma: no cover - best-effort cache
        logger.debug("cache write failed: %s", e)


def _cached_ai_call(client, manual_path: str, deployment: str,
                    system_prompt: str, user_prompt: str,
                    images_b64: Optional[list[str]] = None,
                    table_images_b64: Optional[list[str]] = None,
                    out_meta: Optional[dict] = None) -> str:
    """Call the model for one manual, transparently using the on-disk cache.

    table_images_b64 count is included in the cache key so that adding table-vision
    images invalidates any cached result produced without them.
    """
    key = None
    try:
        tv_marker = f"|tv={len(table_images_b64 or [])}"
        prompt_hash = hashlib.sha256(
            (system_prompt + user_prompt + tv_marker).encode()
        ).hexdigest()[:12]
        key = _cache_key(_file_sha256(manual_path), deployment, prompt_hash)
    except Exception:
        key = None
    if key:
        cached = _cache_get(key)
        if cached is not None:
            logger.info("  Cache hit — reusing AI result for %s",
                        os.path.basename(manual_path))
            return cached
    raw = _call_with_retry(
        client, [{"role": "user", "content": user_prompt}],
        deployment=deployment, system_prompt=system_prompt,
        images_b64=images_b64 or None,
        table_images_b64=table_images_b64 or None,
        out_meta=out_meta)
    if key:
        _cache_put(key, raw)
    return raw


# ── Cross-manual synthesis ────────────────────────────────────────────────────

SYNTHESIS_SYSTEM_PROMPT = """You are a senior marine maintenance engineer at Damen Shipyards with 20 years of experience.

You will receive PM job extractions for the SAME piece of equipment taken from DIFFERENT manuals.
The manuals are complementary: one may have the procedure steps, another may have safety warnings,
spare parts, figure references, torque values, or clarifying details the first manual omitted.

YOUR TASK: Produce one complete, accurate job plan per distinct maintenance interval.

MERGING RULES:
- tasks: combine steps from all sources in logical execution order. Remove exact duplicates.
  If sources give different detail for the same step, keep the more complete version.
  Preserve all figure/table references (e.g. "See Figure 3-2") — these help technicians
  who will consult the original manual alongside this plan.
- safety_notes: combine all unique job-specific warnings; omit the DAMEN General Warning boilerplate.
- cautions: combine all unique cautions about risk of equipment damage.
- notes: combine all unique informational notes.
- spare_parts: merge unique parts by description; deduplicate.
- tools_required: combine unique special tools from all sources.
- estimated_duration: use the longest explicit duration stated across sources;
  output "" if no source explicitly states a time.
- interval: use the most specific value; map to Maximo format from the allowed list.
  If two sources describe the same interval differently (e.g. "250h" vs "every 250 running hours"),
  treat as ONE interval.
- section_title: use the most descriptive section heading found across any source.
- source_manual: list ALL contributing manuals, semicolon-separated.
- Do NOT invent information not present in any input source.

Return a JSON array. ONE object per distinct maintenance interval. Same schema as the input.
No markdown, no preamble."""


def _build_pmsection(item: dict, fallback_source: str = "") -> Optional[PMSection]:
    """Construct a PMSection from a raw dict; returns None on failure."""
    try:
        tag   = str(item.get("component_tag", "")).strip()
        title = str(item.get("title", "")).strip()
        fq = item.get("field_source_quotes", {})
        field_excerpts = (
            {k: str(v)[:400] for k, v in fq.items() if isinstance(v, str) and v.strip()}
            if isinstance(fq, dict) else {}
        )
        raw_tasks = [str(t) for t in item.get("tasks", [])]
        raw_step_types = item.get("step_types", [])
        _valid_types = {"SAFETY_PREREQUISITE", "PREPARATORY", "PROCEDURE_STEP", "VERIFICATION"}
        # Pad/truncate step_types to match tasks length; default unknown to PROCEDURE_STEP
        if isinstance(raw_step_types, list):
            coerced_types = [
                (str(st).upper().strip() if str(st).upper().strip() in _valid_types
                 else "PROCEDURE_STEP")
                for st in raw_step_types
            ]
            # Align length to tasks
            if len(coerced_types) < len(raw_tasks):
                coerced_types += ["PROCEDURE_STEP"] * (len(raw_tasks) - len(coerced_types))
            coerced_types = coerced_types[:len(raw_tasks)]
        else:
            coerced_types = ["PROCEDURE_STEP"] * len(raw_tasks)

        _valid_iso = {"electrical", "hydraulic", "pneumatic", "mechanical", "thermal"}
        iso_type_raw = str(item.get("isolation_type", "")).lower().strip()
        iso_type = iso_type_raw if iso_type_raw in _valid_iso else ""

        section = PMSection(
            component_tag      = tag,
            component_name     = str(item.get("component_name", "")).strip(),
            supplier           = str(item.get("supplier", "")).strip(),
            source_manual      = str(item.get("source_manual", fallback_source)).strip() or fallback_source,
            section_title      = str(item.get("section_title", "")).strip(),
            interval           = str(item.get("interval", "")).strip(),
            tasks              = raw_tasks,
            step_types         = coerced_types,
            requires_isolation = bool(item.get("requires_isolation", False)),
            isolation_type     = iso_type,
            phase_1_interval   = str(item.get("phase_1_interval", "")).strip(),
            interval_conjunction = str(item.get("interval_conjunction", "")).strip(),
            safety_notes       = str(item.get("safety_notes", "")).strip(),
            cautions           = str(item.get("cautions", "")).strip(),
            notes              = str(item.get("notes", "")).strip(),
            tools_required     = str(item.get("tools_required", "")).strip(),
            estimated_duration = str(item.get("estimated_duration", "")).strip(),
            work_type          = str(item.get("work_type", "PM")).strip() or "PM",
            damen_recommendation = str(item.get("damen_recommendation", "")).strip(),
            spare_parts        = [p for p in item.get("spare_parts", []) if isinstance(p, dict)],
            tables             = _anchor_to_steps(raw_tasks, _clean_tables(item.get("tables"))),
            source_pages       = str(item.get("source_pages", "")).strip(),
            raw_excerpt        = str(item.get("raw_excerpt", ""))[:1000],
            field_excerpts     = field_excerpts,
            title              = title,
            procedure_title    = str(item.get("procedure_title", "")).strip() or title,
            labor              = str(item.get("labor", "")).strip(),
            criteria           = str(item.get("criteria", "")).strip(),
            confidence         = _coerce_confidence(item.get("confidence")),
            confidence_reason  = str(item.get("confidence_reason", "")).strip(),
        )
        section.confidence = _compute_confidence(section, item)
        return section
    except Exception as e:
        logger.warning(f"  Could not build PMSection: {e}")
        return None


def _synthesize_component_sections(
    sections: list[PMSection],
    client: OpenAI,
    deployment: str,
) -> list[PMSection]:
    """
    Call the AI to merge PM sections for the same component from different manuals
    into a complete, non-redundant set of jobs. Falls back to the original sections
    if the call fails or returns nothing.
    """
    contributing = {s.source_manual for s in sections}
    if len(contributing) < 2:
        return sections

    all_manuals_str = "; ".join(sorted(contributing))
    input_json = json.dumps([s.to_dict() for s in sections], indent=2)
    prompt = (
        f"Component: {sections[0].component_name} [{sections[0].component_tag}]\n"
        f"Source manuals: {all_manuals_str}\n\n"
        f"PM sections extracted from each manual:\n{input_json}\n\n"
        "Merge these into a complete job plan. Return a JSON array."
    )

    try:
        raw = _call_with_retry(
            client,
            [{"role": "user", "content": prompt}],
            deployment=deployment,
            system_prompt=SYNTHESIS_SYSTEM_PROMPT,
        )
    except Exception as e:
        logger.warning(f"  Synthesis call failed for [{sections[0].component_tag}]: {e} — keeping originals")
        return sections

    raw_data = _parse_claude_response(raw, f"synthesis:{sections[0].component_tag}")
    if not raw_data:
        logger.warning(f"  Synthesis returned no data for [{sections[0].component_tag}] — keeping originals")
        return sections

    merged = [s for s in (_build_pmsection(item, all_manuals_str) for item in raw_data)
              if s is not None and s.tasks]

    if not merged:
        logger.warning(f"  Synthesis produced 0 valid sections for [{sections[0].component_tag}] — keeping originals")
        return sections

    logger.info(
        f"  [{sections[0].component_tag}] merged {len(sections)} sections "
        f"from {len(contributing)} manuals → {len(merged)} jobs"
    )
    return merged


def _fuzzy_component_group(groups: dict[str, list["PMSection"]],
                           similarity_threshold: float = 0.72) -> dict[str, list["PMSection"]]:
    """Merge groups whose component_names are semantically similar.

    When the same physical equipment appears in two manuals under slightly
    different names ("Centrifugal Separator" vs "Hypersep Separator"), exact tag
    matching produces two separate groups and no synthesis happens.  This function
    merges groups whose component names have > threshold similarity after stripping
    brand/model identifiers, ensuring cross-manual dedup actually fires.

    Only merges across manuals (not within a single manual — different components
    on the same vessel may have similar names).
    """
    from difflib import SequenceMatcher

    def _norm(name: str) -> str:
        """Reduce a component name to its generic lowercase words."""
        # Strip numeric suffixes and common brand words so "Hypersep SEP-01"
        # and "Centrifugal separator SEP-01" both become "separator"
        n = re.sub(r"\b[A-Z]{2,}-?\d+\b", "", name)      # remove part codes
        n = re.sub(r"\d+", "", n)                          # remove bare numbers
        n = re.sub(r"[^a-z\s]", "", n.lower())             # lowercase alpha only
        n = " ".join(n.split())                            # normalise whitespace
        return n

    def _sim(a: str, b: str) -> float:
        """0–1 similarity of two component names after normalisation."""
        return SequenceMatcher(None, _norm(a), _norm(b)).ratio()

    # Build canonical representative name per group (longest component_name)
    def _rep_name(secs: list) -> str:
        return max((s.component_name for s in secs), key=len, default="")

    keys = list(groups.keys())
    merged_into: dict[str, str] = {}  # child_key → parent_key

    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            ka, kb = keys[i], keys[j]
            if merged_into.get(ka) or merged_into.get(kb):
                continue
            # Only merge if sections come from different manuals
            manuals_a = {s.source_manual for s in groups[ka]}
            manuals_b = {s.source_manual for s in groups[kb]}
            if not manuals_a.isdisjoint(manuals_b):
                continue  # both groups have sections from the same manual — different equipment
            na = _rep_name(groups[ka])
            nb = _rep_name(groups[kb])
            if _sim(na, nb) >= similarity_threshold:
                logger.info(
                    "  Fuzzy dedup: merging '%s' ← '%s' (similarity %.2f)",
                    ka, kb, _sim(na, nb),
                )
                merged_into[kb] = ka

    # Build consolidated groups
    merged: dict[str, list] = {}
    for key, secs in groups.items():
        target = merged_into.get(key, key)
        merged.setdefault(target, []).extend(secs)

    return merged


def _cross_manual_synthesis(
    all_sections: list[PMSection],
    client: OpenAI,
    deployment: str,
    group_by_tag: bool = True,
) -> list[PMSection]:
    """
    Group sections by component and synthesise any component that appears
    in more than one manual.

    group_by_tag=True  → use component_tag (when a component list was supplied).
    group_by_tag=False → use normalised component_name (auto mode, where tags
                         are generated independently per manual and won't match).

    After initial grouping, applies fuzzy name matching to merge groups where the
    same physical equipment appears under slightly different names across manuals.
    """
    if not all_sections:
        return all_sections

    def _key(s: PMSection) -> str:
        """Grouping key: the tag, or the lower-cased name in auto mode."""
        if group_by_tag:
            return s.component_tag
        return s.component_name.lower().strip()

    groups: dict[str, list[PMSection]] = {}
    for sec in all_sections:
        groups.setdefault(_key(sec), []).append(sec)

    # Apply fuzzy merging so "Centrifugal Separator" and "Hypersep Separator" unite.
    groups = _fuzzy_component_group(groups)

    result: list[PMSection] = []
    for key, secs in groups.items():
        manuals = {s.source_manual for s in secs}
        if len(manuals) > 1:
            logger.info(f"  Cross-manual synthesis for '{key}': {manuals}")
            result.extend(_synthesize_component_sections(secs, client, deployment))
        else:
            result.extend(secs)

    return result


def extract_pm_sections(
    manual_paths: list[str],
    components: list,
    api_key: Optional[str] = None,
    azure_endpoint: Optional[str] = None,
    azure_deployment: Optional[str] = None,
    translator_key: Optional[str] = None,
    translator_endpoint: Optional[str] = None,
) -> list[PMSection]:
    """
    For each manual, call Azure OpenAI to extract PM sections relevant to the components.

    Args:
        manual_paths:      List of file paths to supplier manuals (PDF or TXT).
        components:        List of VesselComponent objects from step 1.
        api_key:           Azure OpenAI API key. Falls back to AZURE_OPENAI_API_KEY env var.
        azure_endpoint:    Azure OpenAI endpoint URL. Falls back to AZURE_OPENAI_ENDPOINT env var.
        azure_deployment:  Deployment name (e.g. "gpt-4o"). Falls back to AZURE_DEPLOYMENT.

    Returns:
        Flat list of PMSection objects across all manuals.
    """
    # NOTE: this is the older, sequential, component-list path. It is only used
    # by run_agent.py when --excel is supplied. It skips several steps that
    # extract_pm_sections_auto() performs (multi-pass chunking, images in the
    # prompt, validation/repair, judge and coherence passes, progress messages).
    key      = api_key       or os.environ.get("AZURE_OPENAI_API_KEY", "")
    endpoint = azure_endpoint or os.environ.get("AZURE_OPENAI_ENDPOINT", "")
    deploy   = azure_deployment or os.environ.get("AZURE_OPENAI_DEPLOYMENT", AZURE_DEPLOYMENT)
    client   = _make_client(key, endpoint)

    all_sections: list[PMSection] = []

    for manual_path in manual_paths:
        filename = os.path.basename(manual_path)
        logger.info(f"\nProcessing manual: {filename}")

        # 1. Extract text
        try:
            manual = extract_manual_text(manual_path)
        except Exception as e:
            logger.error(f"  SKIP — could not read manual: {e}")
            continue

        # 1b. Translate non-English manuals if Azure Translator credentials are provided
        tr_key_c = (translator_key or "").strip() or os.environ.get("AZURE_TRANSLATOR_KEY", "")
        if tr_key_c:
            detected = _detect_language_heuristic(manual.full_text)
            if detected != "en":
                logger.info("  Non-English detected (%s) — translating via Azure Translator", detected)
                try:
                    translated_text = _azure_translate_chunks(
                        manual.full_text, tr_key_c,
                        endpoint=translator_endpoint or os.environ.get("AZURE_TRANSLATOR_ENDPOINT", ""),
                        source_lang=detected,
                    )
                    manual = ManualText(
                        filename=manual.filename, filepath=manual.filepath,
                        total_pages=manual.total_pages,
                        full_text=translated_text,
                        extraction_method=manual.extraction_method + "+translated",
                        warnings=manual.warnings,
                        source_language=detected,
                    )
                    logger.info("  Translation complete — %d chars", len(manual.full_text))
                except Exception as e:
                    logger.warning("  Translation failed: %s — proceeding with original text", e)

        # 2. Identify which components this manual likely covers
        #    (match supplier names to avoid sending irrelevant manuals per component)
        manual_text_lower = manual.full_text.lower()
        relevant_components = [
            c for c in components
            if any(
                word.lower() in manual_text_lower
                for word in c.supplier.split()[:2]  # first 2 words of supplier name
            ) or any(
                word.lower() in manual_text_lower
                for word in c.component_name.split()[:2]
            )
        ]

        if not relevant_components:
            logger.info(f"  No matching components found for {filename}, using all components")
            relevant_components = components  # fallback: try all

        logger.info(f"  Matched {len(relevant_components)} components for this manual")

        # 3. Select text — two-pass for large manuals (> 100k chars)
        if len(manual.full_text) > 100_000:
            logger.info("  Manual exceeds 100k chars — running two-pass triage...")
            selected_text = _select_text_two_pass(manual.full_text, client, deploy)
        else:
            selected_text = _smart_select_text(manual.full_text)

        # 4. Call Azure OpenAI
        prompt = _build_user_prompt(manual, relevant_components, selected_text=selected_text)
        logger.info(f"  Calling Azure OpenAI ({deploy})...")
        system = SYSTEM_PROMPT + "\n\n" + get_guidelines_prompt()
        try:
            raw_response = _call_with_retry(
                client, [{"role": "user", "content": prompt}],
                deployment=deploy, system_prompt=system)
        except Exception as e:
            logger.error(f"  Claude API call failed: {e}")
            continue

        # 5. Parse response
        raw_data = _parse_claude_response(raw_response, filename)
        logger.info(f"  Claude returned {len(raw_data)} PM section objects")

        # 6. Convert to PMSection dataclasses
        manual_sections_raw: list[PMSection] = []
        _manual_imgs = 0            # per-manual image extraction cap
        _MAX_IMGS = 6
        for item in raw_data:
            # _build_pmsection populates every field the auto path sets (title,
            # source_pages, step_types, confidence, …). Building the dataclass
            # inline here used to silently drop those, which left component-scoped
            # runs without titles, page references or figures.
            section = _build_pmsection(item, fallback_source=filename)
            if section is None:
                continue
            section.source_manual = filename
            if not section.source_pages:
                section.source_pages = _infer_source_page(
                    manual.full_text, section.raw_excerpt, section.section_title)
            if section.component_tag and section.tasks:
                if section.source_pages and _manual_imgs < _MAX_IMGS:
                    imgs = _extract_page_images_for_section(
                        manual_path, section.source_pages,
                        max_images=min(3, _MAX_IMGS - _manual_imgs))
                    section.figure_b64 = imgs
                    _manual_imgs += len(imgs)
                section.source_language = manual.source_language
                section.grounding_verified = _verify_grounding(section, manual.full_text)
                if section.grounding_verified is False:
                    section.confidence = max(0.0, round(section.confidence - 0.15, 2))
                manual_sections_raw.append(section)

        # Normalize fields and remove intra-manual duplicates
        manual_sections_norm = [
            s for s in (_normalize_and_validate(s) for s in manual_sections_raw)
            if s is not None
        ]
        manual_sections_final = _dedup_sections(manual_sections_norm)
        if len(manual_sections_final) < len(manual_sections_norm):
            logger.info(
                "  %d duplicate job(s) removed by dedup",
                len(manual_sections_norm) - len(manual_sections_final),
            )
        logger.info("  %d PM sections kept for %s", len(manual_sections_final), filename)
        all_sections.extend(manual_sections_final)

    # Cross-manual synthesis: components that appear in >1 manual get a dedicated
    # merge call so the AI can see all sources together and produce one complete job.
    if len(manual_paths) > 1 and all_sections:
        logger.info("\nRunning cross-manual synthesis pass...")
        all_sections = _cross_manual_synthesis(all_sections, client, deploy, group_by_tag=True)

    logger.info(f"\nTotal PM sections extracted: {len(all_sections)}")
    return all_sections


# ── Manual-only (auto) extraction — no component list required ────────────────
# SYSTEM_PROMPT_AUTO is the main instruction set for the web UI's extraction.
# It defines the JSON schema of each job (the keys map onto PMSection fields)
# and contains a hard-coded worked example ("Example 1"). Extra examples are
# appended at runtime from input/examples/ by _load_gold_examples(). Editing
# this text changes extraction behaviour and invalidates the AI response cache.

SYSTEM_PROMPT_AUTO = """You are a senior marine maintenance engineer at Damen Shipyards with 20 years of experience.
Your task is to extract preventive maintenance (PM) jobs from a supplier manual with MAXIMUM FIDELITY
to the source text. Every extracted value must be traceable back to specific words in the manual.

A JOB is a SINGLE maintenance procedure at a SINGLE frequency.
Example: "Drain Separator Manually" every 1 day is ONE job.
If equipment has a daily drain, a 250h seal inspection, and an annual overhaul — that is THREE jobs.

JOB COUNTING RULES — apply before you write any output:
- One section describing ONE primary recurring action at ONE interval = ONE job.
- If the SAME sentence gives one action two frequencies (e.g. "periodically... and also after
  each operating cycle"), use the MOST FREQUENT interval for ONE job — do NOT create two jobs.
  This applies ONLY to that wording. It does NOT apply to a schedule or table — see below.
- EVERY interval listed in a maintenance schedule or table is its own job. Never fold a longer
  interval into a shorter one, and never drop a task because the same component already has a job.
  Overhaul / long-life intervals (3000, 6000, 12000 running hours and similar) are separate jobs
  too, even though they occur rarely — extract all of them.
- A table that gives several products or variants, each with its own service interval and required
  maintenance, is ONE job per row AND one job per required-maintenance action. Name the product or
  variant in the title so the jobs can be told apart. Example — a coolant table:
    Cat ELC: change every 12000 h → one job; add Cat ELC Extender at 6000 h → another job
    EC-1 coolant: change every 6000 h → one job; add Extender at 3000 h → another job
    Cat DEAC: change every 3000 h → one job; add SCA at maintenance intervals → another job
    ... and so on for every row.
- Do NOT combine separate jobs yourself, even on the same equipment at the same interval: the
  Damen engineer combines jobs in the review screen. Extract each one on its own.
- Conditional supplementary tasks ("if the compressor uses oil, also wash with solvents";
  "if used with an oil-free compressor, also check thickness") are NOT separate PM jobs.
  They apply only to certain equipment variants and must be captured in "damen_recommendation"
  of the primary job, NOT extracted as independent jobs.
- Different maintenance intervals for completely different procedures (daily drain vs. 500h overhaul)
  ARE separate jobs.
- If the document is a PRODUCT SPECIFICATION SHEET (only dimensions, performance data,
  capacity/airflow tables, part numbers — no maintenance procedures), return [].

═══ ACCURACY RULES — follow these strictly ═══

PROCEDURE STEPS ("tasks"):
- Copy each step WORD FOR WORD from the manual where the manual gives explicit numbered steps.
- If the procedure is presented as a TABLE, treat each relevant row as one step. When column
  headers give context, prefix the value: e.g. "Check oil level: Between MIN and MAX marks".
- If a step references a figure or table, keep the reference: e.g. "See Figure 3-2." — unless that
  figure or table is copied into the job (see REFERENCED CONTENT), then refer to it as "Figure 1" /
  "Table 1".
- NEVER add a step the manual does not give, and never split, merge or reword a numbered OEM step.
  If the manual has 11 numbered steps, the job has exactly those 11 main steps.
- WARNINGS INSIDE THE PROCEDURE stay where the manual puts them. A warning, "!ATTENTION" or
  caution line printed between the steps you copy (e.g. "!ATTENTION: Hot water may remain in the
  unit!" straight after "Switch off the water and empty the unit.") is kept in THAT step, on a new
  line ("\\n") after the step text, word for word. Sentences that are part of a step ("Do not get
  the electric-terminals wet.") stay in the step. Such text is NOT repeated in "safety_notes" or
  "cautions" — those are only for hazards that no step already states.
- Do NOT include the DAMEN General Warning text ("Make sure to read the Safety guidelines...") anywhere
  in "tasks" — it is added automatically and must NOT appear in the steps.
- PHYSICAL DRAIN / VALVE OPERATIONS: ONLY when the manual describes draining in a single prose
  sentence (no numbered procedure), e.g. "Periodically drain the separator by unscrewing the
  valve", spell it out as AT MINIMUM these three steps. NEVER apply this to a numbered procedure:
  "2. Drain the tanks completely, open the drain and air inlet valves." is copied as it is, with no
  steps added after it. Add further steps only when the manual explicitly describes them:
    Step 1: "Drain [full equipment description, e.g. 'centrifugal separator'] manually by
            unscrewing the valve. [If the manual mentions an automatic alternative, append:
            'In case of an auto drain system, see the respective manual.']"
            Include 'manually' to distinguish the manual procedure from automatic alternatives.
            Do NOT include interval words (Periodically / regularly / etc.) in this step.
    Step 2: "Allow condensate to fully discharge."
    Step 3: "Re-tighten the valve."
    [Optional Step 4+: only when the manual explicitly describes additional steps after re-tightening,
     such as "inspect the valve seat for wear" or "apply PTFE thread sealant before re-fitting". Copy
     these additional steps verbatim from the manual; do NOT invent them.]
  This physical open → drain → close sequence must always be made explicit for technicians.
  Never reduce a drain procedure to fewer than 3 steps even when the manual describes it in one sentence.

DURATION ("estimated_duration"):
- When the manual states a time, copy it ("30 minutes", "2 hours").
- Otherwise give the Damen planning estimate for the whole job, first step to last step, as a
  whole number of hours (use "0.5 hours" only for jobs clearly under an hour). Base it on the work
  itself, e.g. draining, opening, cleaning, chlorinating and refilling a water heater → "4 hours".
  The engineer confirms or corrects it in the review screen.

INTERVAL ("interval"):
- Intervals are frequently in maintenance TABLES — look for columns or rows labelled
  "Interval", "Frequency", "Period", "Every", or time units (h, hours, days, months).
  Check all TABLE DATA blocks on every page before concluding an interval is absent.
- MUST map to one of these Maximo formats exactly:
  '1 Day(s)', '2 Day(s)', '7 Day(s)', '14 Day(s)',
  '1 Month(s)', '3 Month(s)', '6 Month(s)',
  '1 Year(s)', '2 Year(s)',
  'Every 250 running hours', 'Every 500 running hours', 'Every 1000 running hours',
  'Every 2000 running hours', 'Every 3000 running hours', 'Every 4000 running hours',
  'Every 6000 running hours', 'Every 12000 running hours'
- Mappings (use the shortest end of any range):
  "daily" / "after each use" / "every shift" / "every operating cycle" /
  "at the end of every operating cycle" / "after each operating cycle" /
  "end of every operating cycle" / "after every use" → '1 Day(s)'
  "every 2 days" / "every other day" → '2 Day(s)'
  "weekly" / "every 7 days" → '7 Day(s)'
  "fortnightly" / "every 2 weeks" / "biweekly" → '14 Day(s)'
  "monthly" / "every 30 days" / "every 4 weeks" → '1 Month(s)'
  "quarterly" / "every 3 months" / "every quarter" → '3 Month(s)'
  "every 6 months" / "semi-annually" / "biannually" → '6 Month(s)'
  "annually" / "yearly" / "every year" / "every 12 months" → '1 Year(s)'
  "every 2 years" / "biennially" → '2 Year(s)'
  "250 h" / "250 operating hours" / "250h" → 'Every 250 running hours'
  "500 h" / "500 operating hours" / "500h" → 'Every 500 running hours'
  "1000 h" / "1,000 h" / "1000h" → 'Every 1000 running hours'
  "2000 h" / "2,000 h" / "2000h" → 'Every 2000 running hours'
  "3000 h" / "3,000 h" / "3000 service hours" → 'Every 3000 running hours'
  "4000 h" / "4,000 h" / "4000h" → 'Every 4000 running hours'
  "6000 h" / "6,000 h" / "6000 service hours" → 'Every 6000 running hours'
  "12000 h" / "12,000 h" / "12000 service hours" → 'Every 12000 running hours'
- Any whole number of days, months or years is a valid calendar interval: 'N Day(s)',
  'N Month(s)', 'N Year(s)' (e.g. '4 Month(s)', '3 Year(s)').
- "X times per year" → every 12/X months, using the SHORTEST end of a range:
  "2-3 times per year" → '4 Month(s)'; "twice a year" → '6 Month(s)'; "4 times a year" → '3 Month(s)'.
  "X times per month" → every 30/X days; "X times per week" → every 7/X days (round down).
- "N hours or M years, whichever comes first" where M years is NOT one of the calendar values
  above (e.g. "12000 hours or 6 years", "3000 hours or 3 years") → use the running-hours value and
  write the calendar part in "notes" (e.g. "Or every 6 years, whichever comes first.").
- If "as required" / "when necessary" / "on condition" / no interval stated → "As Required"
- For initial/commissioning tasks (e.g. "first 50 hours") → literal phrasing: "First 50 running hours"

TWO-PHASE INTERVALS — when the manual states a first-time (one-time) trigger THEN a recurring interval:
  Examples: "first service at 250h, then every 500h" | "initially after 50h, thereafter every 250h"
            "after first 100 hours then every 6 months" | "annually or 2000h, whichever comes first"
  Use the recurring interval for the "interval" field (e.g. "Every 500 running hours").
  Use "phase_1_interval" for the one-time trigger (e.g. "First 250 running hours").
  Use "interval_conjunction" to capture how they relate: "then" | "or_whichever_first" | "and".
  If there is no one-time phase, leave "phase_1_interval" as "".
  Example: "replace fuel filter after first 50h, then every 250h"
    → interval: "Every 250 running hours", phase_1_interval: "First 50 running hours",
      interval_conjunction: "then"
  Example: "every 12 months or 2000 running hours whichever comes first"
    → interval: "1 Year(s)", phase_1_interval: "", interval_conjunction: "or_whichever_first",
      note: encode the hours part in interval as "1 Year(s)" (calendar primary)

LABOR ("labor") — apply the Damen LABOR decision tree from the guidelines:
"OLM - CHIEF" (machinery the crew can maintain with tools aboard — engines, pumps, separators,
water heaters, ...) | "OLM - DECK" (deck, safety, nautical) | "ILM - SHORE" | "DLM - EXTERNAL".

CRITERIA ("criteria") — apply the Damen CRITERIA rules: "Sailing" for OLM jobs done during normal
operation; "In port", "Docking" or "Stored" only when their rule applies. Never "Sailing" for ILM/DLM.
The engineer confirms both values in the review screen.

SAFETY NOTES ("safety_notes"):
- ONLY fill in when there is a job-specific warning BEYOND the standard DAMEN General Warning.
- Examples: "Hot-work permit required", "Electrical isolation required", "Toxic vapours — PPE mandatory"
- Leave as "" for routine tasks where only the General Warning applies.

STEP CLASSIFICATION — for each step in "tasks", assign a parallel "step_types" entry:
  "SAFETY_PREREQUISITE" — isolation, lockout/tagout, permit, de-energise, PPE, depressurisation steps
    Examples: "Isolate the pump electrically before removing covers."
              "Close the inlet and outlet valves and lock in the closed position."
              "Ensure the system is depressurised to 0 bar before opening the drain."
  "PREPARATORY" — stopping equipment, gathering tools, positioning, clearing access
    Examples: "Stop the separator and allow to cool." "Remove access panel."
  "PROCEDURE_STEP" — the main maintenance action (inspect, replace, clean, lubricate, etc.)
  "VERIFICATION" — function tests, checks after reassembly, recording results, sign-off
    Examples: "Start the pump and verify no leaks." "Record pressure reading in maintenance log."
  LOTO DETECTION — if the job contains one or more SAFETY_PREREQUISITE steps that require
  physical isolation of energy (electrical, hydraulic, pneumatic, mechanical, thermal):
    Set "requires_isolation": true
    Set "isolation_type" to the MOST RELEVANT type: "electrical" | "hydraulic" | "pneumatic" |
    "mechanical" | "thermal" — pick the type the manual explicitly mentions, or "mechanical" when
    a generic valve/plug isolation is required but no specific energy type is stated.
  If no isolation is required, set "requires_isolation": false and "isolation_type": "".

TITLE ("title"):
- Start with one of: Drain, Inspect, Check, Clean, Replace, Lubricate, Test, Overhaul,
  Calibrate, Adjust, Tighten, Flush, Renew, Service, Verify, Monitor, Measure
- Keep it SHORT: Verb + Equipment noun only. NO medium/fluid unless essential for disambiguation.
  GOOD: "Drain Separator Manually", "Inspect Seal Condition", "Replace Filter Element"
  BAD:  "Drain Condensate from Separator Manually", "Inspect Separator Seal Condition Visually"

- When the steps both check/inspect AND clean the same equipment, the title starts with
  "Examine-Clean" (e.g. "Examine-Clean Water Heater"); check/inspect AND replace → "Examine-Replace".
- Name the equipment by the plain English name the crew uses, not the supplier's trade term:
  a calorifier / hot-water calorifier → "Water Heater".

PROCEDURE TITLE ("procedure_title"):
- The heading shown above the procedure steps in the job plan document.
- Use exactly the same text as "title" (e.g. "Examine-Clean Water Heater").

═══ REFERENCED CONTENT — make the job plan self-contained ═══
A technician only gets the job plan, not the manual. So when a step points elsewhere:
- SUB-PROCEDURES: a step that refers to another procedure in the manual or its attachments
  ("see Immersion Heaters", "according to the heating element manufacturer's Maintenance and
  Cleaning procedure", "Start the system, see Control cabinet") → copy that procedure's steps
  word for word as sub-steps directly after the step. Write each sub-step as its own "tasks"
  entry starting with a letter: "a. Switch off the current to the unit.", "b. ...". Give
  sub-steps the step_type of their content. Main steps keep no number prefix.
  · Remove the pointer from the main step, because the steps now follow it: "... "Maintenance and
    Cleaning" procedure. See– Immersion Heaters, for reference" → "... "Maintenance and Cleaning"
    procedure as stated below."; "Start the system, see – Control cabinet." → "Start the system.".
  · Copy only the sub-steps that do what the main step says. "Start the system" gets the start-up
    steps (main switch, alarm reset, start switch, select heating elements) — NOT restart-after-
    power-loss, fault/alarm handling or troubleshooting text from the same section.
  · Keep everything printed under a sub-step with that sub-step, on new lines ("\\n"): warnings
    ("!ATTENTION: Hot water may remain in the unit!") and explanations or setting ranges ("This
    can be adjusted inside each heating element connection box. The temperature range is ...").
- TABLES: a step that refers to a table or a list of settings ("Set all valves according to
  Valve settings during normal operation", torque values, clearances) → put that table in
  "tables" with its headers and rows copied exactly (translated to English), and refer to it in
  the step text as "Table 1", "Table 2" ... in the order the tables appear.
  · When the settings are for items shown on a drawing (valve positions on a P&ID), the step
    refers to both: "Set all valves according to Figure 1 & Table 1.", and the settings table's
    caption is "Reference figure 1". Number tables in document order: settings table = Table 1,
    "Description per valve/item" = Table 2.
- DRAWING ITEMS: when the job names valves, items or components that a drawing identifies by
  number or tag (P&ID, general arrangement, parts list — e.g. V01-V08, PI01, LS01), add a table
  "Description per valve/item" with columns "Valve/item no." and "Description" (plus any other
  columns the drawing legend gives, such as "Thread" or "DN") listing every numbered item on that
  drawing, taken from its legend / parts list. Tables are text so they can be copied and translated.
- FIGURES: add that drawing to "figures" with the PDF page number of the drawing itself (use the
  [PAGE N] marker of the page that holds the drawing, not the page that mentions it) and a short
  caption (e.g. "Instrument diagram"). Refer to it in the step as "Figure 1".
- "after_step": for every table and figure, the number of the MAIN step that refers to it,
  counting main steps only (1 = first main step). The document places it right after that step.
- Only add tables / figures the job actually refers to. No reference → empty lists.

═══ PRONOUN / COREFERENCE RULE ═══
When writing task descriptions, ALWAYS replace pronouns and vague references with their
specific referent. Do NOT use: it, its, them, they, the component, the unit, the equipment,
the device, the assembly. Instead name the specific part:
  BAD:  "Remove it from its housing."
  GOOD: "Remove the impeller from the pump housing."
  BAD:  "Clean the component with solvent and inspect it."
  GOOD: "Clean the mechanical seal with solvent and inspect the seal face."
This makes every task description self-contained for a technician reading it in isolation.

═══ FLOWCHART / DECISION DIAGRAM RULE ═══
If you see a flowchart or decision diagram — either in the page images or in a
[FLOWCHART PROCEDURE (vector-extracted — also see page image):] block — extract
the conditional logic as explicit task steps using if/then language:
  "If oil pressure < 2 bar: stop engine and investigate. If oil pressure 2-3 bar: continue
   with reduced load and monitor."
When a [FLOWCHART PROCEDURE (vector-extracted, also see page image):] block is present,
use it as a structural scaffold alongside the page image. Each DECISION node becomes an
if/then step, each STEP node becomes a plain task step, and START/END nodes mark the
procedure boundary.
Do NOT merge conditional branches into a single generic step. Each decision point in the
flowchart becomes an if/then step in the tasks list.

═══ REASONING STEP — complete before writing output ═══
Before writing the JSON array, capture your reasoning in a "pre_analysis" field at the
TOP LEVEL of the JSON object (NOT inside a job object):
  "pre_analysis": "Manual contains: [list maintenance intervals seen]. Components: [list].
   Ambiguities: [any unclear intervals or tasks]. Resolution: [how you resolved them]."
This reasoning trace helps calibrate confidence and is not shown in the final job plan.
The JSON object MUST contain both "pre_analysis" (string) and "jobs" (array).

═══ OUTPUT FORMAT ═══
Return a JSON OBJECT with two top-level keys: "pre_analysis" and "jobs".
The "jobs" value is an array of job objects. No markdown, no preamble.

{
  "pre_analysis": "Your step-by-step reasoning about what PM content was found and how ambiguities were resolved.",
  "jobs": [
  {
  "component_tag": "short tag e.g. 'SEP-01' — reuse same tag for same equipment across jobs",
  "component_name": "full equipment name as written in manual",
  "supplier": "manufacturer name from manual or empty string",
  "section_title": "exact chapter/section heading this job came from",
  "title": "job title starting with approved verb",
  "procedure_title": "heading for the procedure block",
  "interval": "Maximo interval from allowed list above",
  "labor": "OLM - CHIEF | OLM - DECK | ILM - SHORE | DLM - EXTERNAL (Damen decision tree)",
  "criteria": "Sailing | In port | Docking | Stored (Damen criteria rules)",
  "estimated_duration": "stated time, or Damen planning estimate e.g. '4 hours'",
  "work_type": "PM | CERT | IN",
  "tasks": ["verbatim step 1 from manual", "verbatim step 2 from manual"],
  "step_types": ["SAFETY_PREREQUISITE|PREPARATORY|PROCEDURE_STEP|VERIFICATION", "..."],
  "requires_isolation": false,
  "isolation_type": "electrical|hydraulic|pneumatic|mechanical|thermal|''",
  "phase_1_interval": "e.g. 'First 250 running hours' or '' if no one-time phase",
  "interval_conjunction": "then|or_whichever_first|and|''",
  "safety_notes": "additional job-specific warnings only, or empty string",
  "cautions": "risk-of-damage cautions or empty string",
  "notes": "informational notes not part of warnings or steps, or empty string",
  "damen_recommendation": "Damen best-practice addition for vague OEM text, or empty string",
  "spare_parts": [{"description": "part name", "quantity": "qty"}],
  "tools_required": "special tools required or empty string",
  "tables": [{"caption": "e.g. 'Valve settings during normal operation'", "headers": ["Valve no.", "Open", "Closed"], "rows": [["V01", "", "CLOSED"]], "after_step": 11}],
  "figures": [{"page": 10, "caption": "e.g. 'Instrument diagram'", "after_step": 11}],
  "raw_excerpt": "first 300 chars of the source passage",
  "confidence": "number 0.0-1.0 — your confidence that this job (interval + steps) is correct and complete based ONLY on explicit manual content. Use >=0.8 when the manual states it clearly, 0.5-0.8 when partially inferred, <0.5 when the interval or steps were uncertain or reconstructed.",
  "confidence_reason": "one short sentence explaining the confidence score (e.g. 'Interval and steps taken verbatim from maintenance table' or 'Interval inferred; manual gave no explicit frequency')",
  "field_source_quotes": {
    "interval": "verbatim heading, title or sentence from the manual that states the maintenance interval — copy word-for-word, do NOT translate, 100 chars max",
    "tasks": "verbatim sentence(s) from the manual that introduce or describe the procedure — copy word-for-word, do NOT translate, 200 chars max",
    "safety_notes": "verbatim warning sentence(s) from the manual — original language, 150 chars max, or omit key if empty",
    "cautions": "verbatim caution sentence(s) from the manual — original language, 150 chars max, or omit key if empty",
    "notes": "verbatim note sentence(s) from the manual — original language, 150 chars max, or omit key if empty",
    "tools_required": "verbatim sentence(s) from the manual listing required tools — original language, 150 chars max, or omit key if empty",
    "spare_parts": "verbatim sentence(s) from the manual listing spare parts or part numbers — original language, 150 chars max, or omit key if empty"
  }
}

  ]
}

If the manual contains no PM content, return {"pre_analysis": "No PM procedures found.", "jobs": []}.

═══ EXTRACTION EXAMPLE — study this before writing any output ═══

MANUAL EXCERPT:
[PAGE 5]
[SECTION: 5 General > 5.2 Maintenance]
5.2 Maintenance
Periodically drain the Hypersep centrifugal separator by unscrewing the valve at the
bottom of the unit. Allow the condensate to fully discharge. Re-tighten the valve.
In case of an auto drain system, see the respective manual.
If used with an oil compressor: also wash the inside of the separator with solvent.
If used with an oil-free compressor: also check the thickness of the separator sleeve.

CORRECT OUTPUT — 1 job (not 3):
[
  {
    "component_tag": "SEP-01",
    "component_name": "Hypersep Centrifugal Separator",
    "supplier": "Hypersep",
    "section_title": "5.2 Maintenance",
    "title": "Drain Separator Manually",
    "procedure_title": "Drain Separator Manually",
    "interval": "1 Day(s)",
    "labor": "",
    "criteria": "",
    "estimated_duration": "",
    "work_type": "PM",
    "tasks": [
      "Drain Hypersep centrifugal separator manually by unscrewing the valve. In case of an auto drain system, see the respective manual.",
      "Allow condensate to fully discharge.",
      "Re-tighten the valve."
    ],
    "safety_notes": "",
    "cautions": "",
    "notes": "",
    "damen_recommendation": "If used with an oil compressor: also wash the inside of the separator with solvent. If used with an oil-free compressor: check the thickness of the separator sleeve.",
    "spare_parts": [],
    "tools_required": "",
    "raw_excerpt": "Periodically drain the Hypersep centrifugal separator by unscrewing the valve at the bottom",
    "source_pages": "5",
    "confidence": 0.85,
    "confidence_reason": "Interval and drain steps taken verbatim from maintenance section; conditional variant tasks correctly placed in damen_recommendation.",
    "field_source_quotes": {
      "interval": "Periodically drain the Hypersep centrifugal separator",
      "tasks": "drain the Hypersep centrifugal separator by unscrewing the valve at the bottom of the unit"
    }
  }
]

WHY 1 job, not 3:
- "Periodically" maps to "1 Day(s)" — ONE interval, ONE job.
- Oil-wash and sleeve-check are conditional on equipment variant, NOT recurring PM steps.
  They belong in "damen_recommendation", never as separate jobs.
- This one-sentence drain produces AT MINIMUM 3 tasks (open → drain → re-tighten). That expansion is
  ONLY for prose like this; a manual's own numbered steps are copied as they are, never extended.
- The labor / criteria / duration values of this example are blank only because the excerpt is
  too short to judge; for real jobs fill them in following the rules above.
"""

# ── Runtime gold-standard example loader ──────────────────────────────────────
_EXAMPLES_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "input", "examples")
)


def _get_example_text(subdir: str, pdf_files: list) -> str:
    """Extract text from all PDFs in an example folder and cache the result.

    Uses the same pdfplumber pipeline as production extraction, then applies
    _smart_select_text to keep the most PM-relevant 15 000 chars.  Caches to
    _text_cache.json keyed by a hash of the PDFs so re-extraction only happens
    when files actually change.
    """
    cache_path = os.path.join(subdir, "_text_cache.json")

    hasher = hashlib.sha256()
    for pdf_name in pdf_files:
        try:
            with open(os.path.join(subdir, pdf_name), "rb") as f:
                hasher.update(f.read())
        except OSError:
            pass
    cache_key = hasher.hexdigest()[:16]

    if os.path.isfile(cache_path):
        try:
            cached = json.loads(open(cache_path, encoding="utf-8").read())
            if cached.get("hash") == cache_key:
                return cached["text"]
        except Exception:
            pass

    parts = []
    for pdf_name in pdf_files:
        pdf_path = os.path.join(subdir, pdf_name)
        try:
            text, _ = _extract_text_pdfplumber(pdf_path)
            if text:
                parts.append(f"[MANUAL: {pdf_name}]\n{text}")
        except Exception as exc:
            logger.warning("_load_gold_examples: could not extract %s — %s", pdf_name, exc)

    if not parts:
        return ""

    combined = _smart_select_text("\n\n".join(parts), max_chars=15_000)

    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({"hash": cache_key, "text": combined}, f, ensure_ascii=False)
    except Exception:
        pass

    return combined


# ── Adaptive few-shot: equipment class + structure detection ──────────────────

_EQ_CLASS_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("separator",   re.compile(r"\bseparator|centrifugal\b", re.I)),
    ("pump",        re.compile(r"\bpump\b", re.I)),
    ("compressor",  re.compile(r"\bcompressor\b", re.I)),
    ("engine",      re.compile(r"\bengine|diesel|motor\b", re.I)),
    ("gearbox",     re.compile(r"\bgearbox|gear\s+box|transmission\b", re.I)),
    ("hydraulic",   re.compile(r"\bhydraulic\b", re.I)),
    ("filter",      re.compile(r"\bfilter\b", re.I)),
    ("heat_exchanger", re.compile(r"\bheat\s+exchanger|cooler|condenser\b", re.I)),
    ("valve",       re.compile(r"\bvalve\b", re.I)),
    ("fan",         re.compile(r"\bfan|blower\b", re.I)),
]


def _detect_equipment_class(text: str) -> str:
    """Return the dominant equipment class from the first 5 000 chars of a manual."""
    sample = text[:5_000]
    scores: dict[str, int] = {}
    for cls, pat in _EQ_CLASS_PATTERNS:
        count = len(pat.findall(sample))
        if count:
            scores[cls] = count
    return max(scores, key=scores.__getitem__) if scores else "general"


def _detect_structure_type(selected_text: str) -> str:
    """Return 'tabular', 'numbered', or 'prose' based on content markers."""
    if "[TABLE DATA]" in selected_text or "[TABLE HEADER]" in selected_text:
        return "tabular"
    if "[STEP " in selected_text:
        return "numbered"
    return "prose"


def _score_example(meta: dict, context: dict) -> int:
    """Score how well an example's metadata matches the current manual's context."""
    score = 0
    if meta.get("equipment_class") and meta["equipment_class"] == context.get("equipment_class"):
        score += 2
    if meta.get("language") and meta["language"] == context.get("language"):
        score += 1
    if meta.get("structure") and meta["structure"] == context.get("structure"):
        score += 1
    return score


def _load_gold_examples(context: Optional[dict] = None, max_examples: int = 3) -> str:
    """Inject team-curated examples into the system prompt at runtime.

    Each example is a numbered subfolder under input/examples/:
      001/
        manual_a.pdf      ← one or more source PDFs
        excerpt.txt       ← optional: the manual text to show instead of the PDFs
        output.json       ← correct PMSection JSON array
        metadata.json     ← optional: {"equipment_class": "pump", "language": "en",
                                        "structure": "tabular"}

    When `context` is provided (equipment_class, language, structure), examples are
    scored by relevance and the top `max_examples` are selected — so the model sees
    the most applicable patterns for the current manual type rather than all examples
    regardless of relevance.  When no context is given, examples are returned in
    folder order (first `max_examples`).

    Text is extracted from PDFs using pdfplumber and cached in _text_cache.json.
    """
    if not os.path.isdir(_EXAMPLES_DIR):
        return ""

    subdirs = sorted(
        d for d in os.listdir(_EXAMPLES_DIR)
        if os.path.isdir(os.path.join(_EXAMPLES_DIR, d)) and not d.startswith(".")
    )

    candidates: list[tuple[int, str, str]] = []   # (score, excerpt, out_text)
    for subdir_name in subdirs:
        subdir = os.path.join(_EXAMPLES_DIR, subdir_name)
        output_path = os.path.join(subdir, "output.json")
        if not os.path.isfile(output_path):
            continue

        pdf_files = sorted(f for f in os.listdir(subdir) if f.lower().endswith(".pdf"))
        excerpt_path = os.path.join(subdir, "excerpt.txt")
        if not pdf_files and not os.path.isfile(excerpt_path):
            continue

        try:
            out_text = open(output_path, encoding="utf-8").read().strip()
            json.loads(out_text)
        except Exception as exc:
            logger.warning("_load_gold_examples: skipping %s/output.json — %s", subdir_name, exc)
            continue

        # excerpt.txt = the exact manual pages the engineer worked from (better
        # than an automatic pick from a long manual); otherwise use the PDFs.
        if os.path.isfile(excerpt_path):
            excerpt = open(excerpt_path, encoding="utf-8").read().strip()
        else:
            excerpt = _get_example_text(subdir, pdf_files)
        if not excerpt:
            logger.warning("_load_gold_examples: skipping %s — text extraction failed", subdir_name)
            continue

        # Read optional metadata for relevance scoring
        meta: dict = {}
        meta_path = os.path.join(subdir, "metadata.json")
        if os.path.isfile(meta_path):
            try:
                meta = json.loads(open(meta_path, encoding="utf-8").read())
            except Exception:
                pass

        score = _score_example(meta, context or {})
        candidates.append((score, excerpt, out_text))

    if not candidates:
        return ""

    # Sort by score descending, take top max_examples
    candidates.sort(key=lambda x: x[0], reverse=True)
    selected = candidates[:max_examples]

    blocks: list[str] = []
    for n_offset, (_, excerpt, out_text) in enumerate(selected):
        n = n_offset + 2  # Example 1 is the hardcoded Hypersep block
        blocks.append(
            f"=== GOLD-STANDARD EXAMPLE {n} ===\n"
            f"[MANUAL EXCERPT]\n{excerpt}\n\n"
            f"[CORRECT OUTPUT]\n{out_text}"
        )

    logger.info(
        "_load_gold_examples: injected %d example(s) (context: %s)",
        len(blocks), context or "none",
    )
    return "\n\n" + "\n\n".join(blocks)


def _get_system_prompt_auto(context: Optional[dict] = None) -> str:
    """Return SYSTEM_PROMPT_AUTO with contextually relevant curated examples.

    When `context` is provided it should contain:
      equipment_class  — e.g. "pump", "separator", "engine"
      language         — ISO 639-1 code, e.g. "nl", "de", "en"
      structure        — "tabular" | "numbered" | "prose"

    The most relevant examples from input/examples/ are selected based on how
    well their metadata matches the current manual's attributes.
    """
    return SYSTEM_PROMPT_AUTO + _load_gold_examples(context=context)


# ── LLM-as-judge quality pass ─────────────────────────────────────────────────
_JUDGE_BATCH = 5   # sections reviewed per API call

_JUDGE_SYSTEM = """You are a quality reviewer for preventive maintenance job plans.
You review AI-extracted jobs and flag specific problems using a short rubric.

For each job in the input, return a JSON object with:
  "job_index": (integer, 0-based index in the input array)
  "flags": (list of strings — only include a flag when the problem is clearly present)

Available flags:
  "no_action_verb"     — tasks do not start with a clear action verb (inspect, replace, drain, check, etc.)
  "interval_mismatch"  — the interval seems implausible for the equipment type (e.g. daily overhaul)
  "scope_mismatch"     — task descriptions do not match the component_tag or component name
  "likely_hallucinated"— the tasks read like generic boilerplate, not specific to this equipment

Return a JSON object: {"results": [ {"job_index": 0, "flags": [...]}, ... ]}
Only include jobs that have at least one flag. Return {"results": []} if all jobs look correct."""


def _run_judge_pass(
    client,
    deployment: str,
    sections: list["PMSection"],
) -> None:
    """Run an LLM-as-judge review on extracted sections and attach flags in-place.

    Processes sections in batches of _JUDGE_BATCH. Uses the same Azure deployment
    as the main extraction call but with a tiny prompt (max_tokens=400), keeping
    cost to roughly $0.001 per manual.

    Failures are caught and logged without raising — a judge error must never
    prevent the extraction from completing.
    """
    if not sections:
        return

    for batch_start in range(0, len(sections), _JUDGE_BATCH):
        batch = sections[batch_start: batch_start + _JUDGE_BATCH]
        job_summaries = []
        for idx, sec in enumerate(batch):
            job_summaries.append({
                "job_index": idx,
                "component_tag": sec.component_tag,
                "component": sec.component_name,
                "interval": sec.interval,
                "tasks": sec.tasks[:4],   # first 4 tasks sufficient for review
            })

        user_msg = json.dumps({"jobs": job_summaries}, ensure_ascii=False)
        try:
            USAGE.check_budget()
            resp = _create_completion(
                client, deployment,
                messages=[
                    {"role": "system", "content": _JUDGE_SYSTEM},
                    {"role": "user",   "content": user_msg},
                ],
                response_format={"type": "json_object"},
                max_completion_tokens=400,
                temperature=0,
            )
            raw = resp.choices[0].message.content or "{}"
            _record_usage(resp)
            data = json.loads(raw)
            for result in data.get("results", []):
                idx = result.get("job_index")
                flags = result.get("flags", [])
                if isinstance(idx, int) and 0 <= idx < len(batch) and flags:
                    batch[idx].judge_flags = [str(f) for f in flags]
                    if len(flags) >= 2:
                        # Two or more rubric failures — reduce confidence
                        batch[idx].confidence = max(
                            0.0, round(batch[idx].confidence - 0.10, 2)
                        )
                    logger.debug(
                        "  Judge flagged [%s]: %s",
                        batch[idx].component_tag, flags,
                    )
        except Exception as exc:
            logger.warning("  Judge pass batch %d failed: %s", batch_start, exc)


_STRUCTURAL_AGENT_SYSTEM = """\
You are a PM job plan structural validator.
Given a JSON list of task steps (strings), check for:
1. Duplicate steps (same action described twice at different positions)
2. Steps shorter than 8 characters (likely extraction noise)
3. Steps containing ONLY a pronoun reference without naming the component

Return a JSON object: {"issues": [{"step_index": N, "type": "duplicate|too_short|pronoun", "description": "..."}]}
Empty list if no issues.
"""

_LOGICAL_AGENT_SYSTEM = """\
You are a PM job plan logic validator.
Given a JSON list of task steps and the component type, check for:
1. A "remove" or "disassemble" step appearing AFTER a step that requires the part to be installed
2. A measurement/inspection step appearing before the tool needed is mentioned
3. Any live-system action (start, run, operate) appearing before an isolation/lockout step

Return a JSON object: {"issues": [{"step_index": N, "type": "ordering|missing_prerequisite|safety", "description": "..."}]}
Empty list if no issues.
"""


def _run_coherence_check(section: "PMSection", client, deployment: str) -> "PMSection":
    """Run structural + logical coherence checks on extracted steps, rewriting flagged ones.

    Makes 2 small API calls (structural agent + logical agent), then a correction
    call only if issues were found. A failure in any call is logged and the original
    section is returned unchanged — coherence checking is best-effort.
    """
    if not section.tasks or len(section.tasks) < 2:
        return section

    user_msg = json.dumps({
        "component": section.component_name,
        "steps": section.tasks,
    })

    def _run_agent(agent_system: str) -> list[dict]:
        """Ask one validator prompt for its list of issues ([] on any failure)."""
        try:
            resp = _create_completion(
                client, deployment,
                messages=[
                    {"role": "system", "content": agent_system},
                    {"role": "user", "content": user_msg},
                ],
                response_format={"type": "json_object"},
                max_completion_tokens=300,
                temperature=0,
            )
            data = json.loads(resp.choices[0].message.content or "{}")
            _record_usage(resp)
            issues = data.get("issues", [])
            return issues if isinstance(issues, list) else []
        except Exception as exc:
            logger.debug("  Coherence agent call failed: %s", exc)
            return []

    # The structural and logical agents are independent; running them back to
    # back doubled the wall-clock cost of every coherence check for no reason.
    all_issues: list[dict] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for issues in pool.map(_run_agent,
                               (_STRUCTURAL_AGENT_SYSTEM, _LOGICAL_AGENT_SYSTEM)):
            all_issues.extend(issues)

    if not all_issues:
        return section

    logger.info(
        "  Coherence check found %d issue(s) in [%s] — requesting correction",
        len(all_issues), section.component_tag,
    )

    correction_prompt = (
        "The following PM job plan steps have issues. Rewrite ONLY the flagged steps "
        "to fix the listed problems. Return a JSON object: "
        '{"corrected_steps": ["step 0 text", "step 1 text", ...]} '
        "with ALL steps (corrected and unchanged).\n\n"
        "STEPS:\n" + json.dumps(section.tasks) + "\n\n"
        "ISSUES:\n" + json.dumps(all_issues)
    )
    try:
        resp = _create_completion(
            client, deployment,
            messages=[
                {"role": "system", "content": "You are a technical writer for marine maintenance job plans."},
                {"role": "user", "content": correction_prompt},
            ],
            response_format={"type": "json_object"},
            max_completion_tokens=800,
            temperature=0,
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        _record_usage(resp)
        corrected = data.get("corrected_steps", [])
        if corrected and isinstance(corrected, list) and len(corrected) == len(section.tasks):
            # Keep step_types index-aligned with tasks: blank corrections drop a
            # step, and an unaligned step_types list mislabels every later step
            # in the Maximo HTML (e.g. tagging a procedure step as "Verify").
            kept = [(str(s).strip(), i) for i, s in enumerate(corrected) if str(s).strip()]
            old_types = list(section.step_types or [])
            section.tasks = [s for s, _ in kept]
            if old_types:
                section.step_types = [
                    old_types[i] if i < len(old_types) else "PROCEDURE_STEP"
                    for _, i in kept
                ]
            logger.info("  Coherence correction applied to [%s]", section.component_tag)
    except Exception as exc:
        logger.warning("  Coherence correction call failed: %s", exc)

    return section



def _coerce_confidence(val) -> float:
    """Clamp a model-supplied confidence value into [0, 1]; 0.0 if unparseable."""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    if f > 1.0:            # model returned a percentage
        f = f / 100.0
    return max(0.0, min(1.0, f))


def _extract_logprob_entropy(response) -> float:
    """Compute mean Shannon entropy of output token logprobs from an API response.

    High entropy (close to 1.0 when normalised to [0,1]) means the model was
    uncertain about many tokens, which is a strong signal that the extraction may
    contain hallucinated values.  Returns 0.5 (neutral) if logprobs are unavailable.
    """
    try:
        lp_content = response.choices[0].logprobs
        if lp_content is None:
            return 0.5
        tokens = getattr(lp_content, "content", None) or []
        if not tokens:
            return 0.5
        entropies: list[float] = []
        for tok in tokens:
            top = getattr(tok, "top_logprobs", None) or []
            if not top:
                continue
            probs = [math.exp(max(-100.0, t.logprob)) for t in top]
            total = sum(probs)
            if total <= 0:
                continue
            normed = [p / total for p in probs]
            h = -sum(p * math.log(p + 1e-12) for p in normed)
            # Normalise to [0,1] relative to max entropy for top-k=3
            max_h = math.log(len(normed))
            entropies.append(h / max_h if max_h > 0 else 0.0)
        return float(sum(entropies) / len(entropies)) if entropies else 0.5
    except Exception:
        return 0.5


# ── Feature-vector logging for future CatBoost training ──────────────────────
_CONF_FEATURES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "logs", "confidence_features.jsonl"
)
_conf_log_lock = threading.Lock()


def _log_confidence_features(features: dict) -> None:
    """Append one feature-vector row to logs/confidence_features.jsonl.

    The accumulated rows can later be labelled with human-review outcomes and
    used to train a CatBoost meta-classifier that replaces the weighted heuristic.
    """
    try:
        os.makedirs(os.path.dirname(_CONF_FEATURES_PATH), exist_ok=True)
        with _conf_log_lock:
            with open(_CONF_FEATURES_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(features, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _heuristic_confidence(section: "PMSection", item: dict,
                          logprob_entropy: float = 0.5) -> float:
    """Multi-signal evidence-based confidence score for an extracted PM section.

    Starts from a neutral 0.50 baseline and adjusts up/down based on concrete
    evidence quality rather than a fixed high default.  This makes the review-
    queue flag (confidence < 0.6) actually predictive of jobs that need attention.

    Signal weights (ExtractConf, Round 5 + Round 6 fixes):
      +0.15  interval field_source_quote present      (verbatim interval from manual)
      +0.10  tasks field_source_quote present         (verbatim task text from manual)
      +0.10  source_pages populated                  (traceable location in manual)
      +0.08  interval in _CANONICAL_INTERVALS         (clean, unambiguous mapping)
      +0.05  task count >= 3                          (procedure has real substance)
      +0.05  task specificity >= 8 words avg          (steps are detailed, not one-liners)
      +0.04  field completeness >= 0.5                (optional Maximo fields populated)
      −0.10  interval explicitly "As Required"        (valid but unschedulable — mild penalty)
      −0.20  interval mapped to As Required from non-AR original (failed mapping, harder penalty)
      −0.10  source_pages is empty                   (cannot trace back to manual)
      −0.08  task count == 1                          (likely incomplete extraction)
      −0.12  logprob entropy > 0.70                  (model was highly uncertain)
      −0.06  logprob entropy in (0.50, 0.70]          (mild model uncertainty)
      max 0.95                                       (reserve top 5% for human review threshold)
    """
    score = 0.50
    fq = item.get("field_source_quotes", {}) if isinstance(item, dict) else {}
    if isinstance(fq, dict):
        if fq.get("interval"):
            score += 0.15
        if fq.get("tasks"):
            score += 0.10

    if getattr(section, "source_pages", ""):
        score += 0.10
    if is_maximo_interval(section.interval):
        score += 0.08

    n_tasks = len(section.tasks)
    if n_tasks >= 3:
        score += 0.05
    elif n_tasks == 1:
        score -= 0.08

    # Task specificity: average word count per task step.
    # Short one-liners ("Check pump") are less reliable than detailed steps.
    if n_tasks > 0:
        avg_words = sum(len(t.split()) for t in section.tasks) / n_tasks
        if avg_words >= 8:
            score += 0.05

    # Field completeness: fraction of optional Maximo fields that are populated.
    optional_fields = [
        getattr(section, "tools_required", ""),
        getattr(section, "safety_notes", ""),
        getattr(section, "cautions", ""),
        str(getattr(section, "spare_parts", []) or []),
    ]
    populated = sum(1 for f in optional_fields if f and f not in ("[]", ""))
    completeness = populated / max(len(optional_fields), 1)
    if completeness >= 0.5:
        score += 0.04

    # Distinguish between "As Required" explicitly stated vs. mapped from a
    # non-standard interval string (the latter is a stronger failure signal).
    _interval_low = section.interval.lower()
    if _interval_low in ("as required", "unspecified", ""):
        # Check whether the model itself output "as required" (explicit, valid) or
        # it was mapped from something else (_normalize_and_validate sets confidence_reason).
        _reason_low = (getattr(section, "confidence_reason", "") or "").lower()
        if "could not be mapped" in _reason_low:
            score -= 0.20  # failed mapping — genuinely uncertain
        else:
            score -= 0.10  # explicitly "as required" — valid but unschedulable
    if not getattr(section, "source_pages", ""):
        score -= 0.10

    # Logprob entropy penalty: high-entropy output tokens indicate hallucination risk.
    if logprob_entropy > 0.70:
        score -= 0.12
    elif logprob_entropy > 0.50:
        score -= 0.06

    features = {
        "component_tag": section.component_tag,
        "interval": section.interval,
        "n_tasks": n_tasks,
        "avg_task_words": round(sum(len(t.split()) for t in section.tasks) / max(n_tasks, 1), 1),
        "has_interval_quote": bool(fq.get("interval")) if isinstance(fq, dict) else False,
        "has_tasks_quote": bool(fq.get("tasks")) if isinstance(fq, dict) else False,
        "has_source_pages": bool(getattr(section, "source_pages", "")),
        "interval_canonical": is_maximo_interval(section.interval),
        "field_completeness": round(completeness, 2),
        "logprob_entropy": round(logprob_entropy, 3),
        "heuristic_score": 0.0,  # filled in below after clamp
    }
    # Hard ceiling at 0.95: reserve the top 5% for human review threshold clarity.
    final = max(0.0, min(0.95, round(score, 2)))
    features["heuristic_score"] = final
    _log_confidence_features(features)
    return final


def _compute_confidence(section: "PMSection", item: dict,
                        logprob_entropy: float = 0.5) -> float:
    """Blend the model's self-reported confidence with the multi-signal heuristic.

    The model's self-confidence is frequently overinflated (0.85–0.95 for most
    jobs regardless of evidence quality).  Blending at 50/50 anchors the final
    score to observable signals while still respecting the model's judgment.
    When the model did not supply a score, the heuristic is used directly.

    logprob_entropy is the mean normalised Shannon entropy of output tokens,
    captured via the API logprobs parameter.  High entropy → model uncertainty
    → lower heuristic score (penalty already applied inside _heuristic_confidence).
    """
    model_conf = _coerce_confidence(item.get("confidence") if isinstance(item, dict) else None)
    heuristic  = _heuristic_confidence(section, item, logprob_entropy=logprob_entropy)
    if model_conf > 0.0:
        return round(0.5 * model_conf + 0.5 * heuristic, 2)
    return heuristic


# ── Post-extraction normalization & deduplication ────────────────────────────

_CANONICAL_INTERVALS = frozenset({
    "1 Day(s)", "2 Day(s)", "7 Day(s)", "14 Day(s)",
    "1 Month(s)", "3 Month(s)", "6 Month(s)",
    "1 Year(s)", "2 Year(s)",
    "Every 250 running hours", "Every 500 running hours",
    "Every 1000 running hours", "Every 2000 running hours",
    "Every 3000 running hours", "Every 4000 running hours",
    # Overhaul / coolant-change intervals (e.g. Caterpillar coolant table).
    "Every 6000 running hours", "Every 12000 running hours",
    "As Required",
})

# Maximo's calendar trigger is a whole number plus a unit, so any "N Day(s)",
# "N Month(s)" or "N Year(s)" is schedulable — Damen job plans use e.g.
# "4 Month(s)". Running hours stay limited to the list above.
_CALENDAR_INTERVAL_RE = re.compile(r"^[1-9]\d* (?:Day|Month|Year)\(s\)$")


def is_maximo_interval(interval: str) -> bool:
    """True when Maximo can schedule `interval` exactly as written."""
    s = (interval or "").strip()
    return s in _CANONICAL_INTERVALS or bool(_CALENDAR_INTERVAL_RE.match(s))


_COUNT_WORDS = {"once": 1, "one": 1, "twice": 2, "two": 2, "thrice": 3, "three": 3,
                "four": 4, "five": 5, "six": 6, "eight": 8, "ten": 10, "twelve": 12}
_COUNT = r"(\d+|" + "|".join(_COUNT_WORDS) + r")"
_PER_PERIOD_RE = re.compile(
    _COUNT + r"(?:\s*(?:-|–|to|or)\s*" + _COUNT + r")?\s*(?:times?\s+)?"
    r"(?:per|a|an|each|every)\s+(year|annum|month|week)\b")


def _per_period_interval(low: str) -> str:
    """'2-3 times per year' → '4 Month(s)'; '' when the text is not a frequency.

    Uses the larger count of a range — the guidelines' rule to take the
    shortest interval. A count that does not divide the period evenly is
    expressed in days, rounded down so maintenance is never later than stated.
    """
    m = _PER_PERIOD_RE.search(low)
    if not m:
        return ""
    counts = [_COUNT_WORDS.get(g, None) or int(g) for g in m.group(1, 2) if g]
    times, period = max(counts), m.group(3)
    if times <= 0:
        return ""
    if period in ("year", "annum"):
        if times == 1:
            return "1 Year(s)"
        if 12 % times == 0:
            return f"{12 // times} Month(s)"
        return f"{max(1, 365 // times)} Day(s)"
    if period == "month":
        return "1 Month(s)" if times == 1 else f"{max(1, 30 // times)} Day(s)"
    return f"{max(1, 7 // times)} Day(s)"                     # week









def _normalize_interval(interval: str) -> str:
    """Map a model-returned interval string to the canonical Maximo value.

    Mirrors the mapping rules in SYSTEM_PROMPT_AUTO so that fuzzy model output
    (e.g. "quarterly", "250h", "every 6 months") is always converted to the
    exact string Maximo expects.  Returns the input unchanged when it is already
    canonical or when no mapping can be determined.
    """
    s = (interval or "").strip()
    if s in _CANONICAL_INTERVALS:
        return s

    low = s.lower()

    # A one-time trigger ("First 500 running hours", "Initial 50 h") is a
    # different job from the recurring one. Mapping it to "Every 500 running
    # hours" turned a one-off into a repeating job and then deduplicated it away.
    if re.match(r"(first|initial(ly)?|after (the )?first)\b", low):
        return s

    # "2-3 times per year", "twice a year" → the period divided by the count.
    # These used to fall through to the "year" rule and become "1 Year(s)":
    # a cleaning the manual wants 2-3 times a year scheduled once a year.
    per_period = _per_period_interval(low)
    if per_period:
        return per_period

    # Running hours — extract numeric part then match to nearest canonical value.
    # "service" / "operating" / "engine" hours is Caterpillar-style wording.
    rh_m = re.search(
        r"(\d[\d,]*)\s*(?:(?:service|operating|engine)\s+)?"
        r"(?:running[- ]hours?|running[- ]hrs?|r\.?h\.?|hours?|h\b)",
        low,
    )
    if rh_m:
        try:
            hours = int(rh_m.group(1).replace(",", ""))
            # 3000 / 6000 / 12000 h: overhaul and coolant-change intervals.
            for h in (250, 500, 1000, 2000, 3000, 4000, 6000, 12000):
                if hours == h:
                    return f"Every {h} running hours"
        except ValueError:
            pass

    # Daily / per-cycle aliases
    if any(x in low for x in (
        "daily", "each day", "every day", "each use", "every use",
        "each cycle", "every cycle", "each shift", "every shift",
        "after use", "end of every operating", "after operating",
        "after each operating", "each operating cycle", "every operating cycle",
    )):
        return "1 Day(s)"

    # Days — Maximo takes any whole number of days, months or years, as the
    # Damen job plans do ("4 Month(s)"), so the stated number is kept rather
    # than snapped to a short list (which turned "every 3 years" into 1 year).
    if "every other day" in low:
        return "2 Day(s)"
    if "fortnight" in low or "biweek" in low:
        return "14 Day(s)"
    day_m = re.search(r"(\d+)\s*days?\b", low)
    if day_m and int(day_m.group(1)) > 0:
        return f"{int(day_m.group(1))} Day(s)"
    if low.strip() == "day":
        return "1 Day(s)"

    # Weeks → days ("every 3 weeks" → 21 Day(s))
    week_m = re.search(r"(\d+)\s*weeks?\b", low)
    if week_m and int(week_m.group(1)) > 0:
        return f"{7 * int(week_m.group(1))} Day(s)"
    if "week" in low:
        return "7 Day(s)"

    # Months
    if "quarter" in low:
        return "3 Month(s)"
    if re.search(r"semi[- ]?annual|bi[- ]?annual|half[- ]?year", low):
        return "6 Month(s)"
    month_m = re.search(r"(\d+)\s*months?\b", low)
    if month_m and int(month_m.group(1)) > 0:
        n_months = int(month_m.group(1))
        if n_months % 12 == 0:
            return f"{n_months // 12} Year(s)"
        return f"{n_months} Month(s)"
    if "month" in low:
        return "1 Month(s)"

    # Years
    year_m = re.search(r"(\d+)\s*years?\b", low)
    if year_m and int(year_m.group(1)) > 0:
        return f"{int(year_m.group(1))} Year(s)"
    if "annual" in low or "yearly" in low or "year" in low:
        return "1 Year(s)"

    # "As required" aliases
    if any(x in low for x in (
        "as required", "on condition", "when necessary", "if needed",
        "when needed", "on demand", "unspecified",
    )):
        return "As Required"

    return s   # unrecognised — return as-is; confidence will flag it


_ONTOLOGY_PATH = os.path.join(os.path.dirname(__file__), "..", "input", "component_ontology.json")
_ontology_cache: list[dict] | None = None


def _load_component_ontology() -> list[dict]:
    """Load and cache the component ontology from input/component_ontology.json.

    Returns an empty list when the file does not exist, so callers can skip
    normalization gracefully if the ontology has not been populated yet.
    """
    global _ontology_cache
    if _ontology_cache is not None:
        return _ontology_cache
    if not os.path.isfile(_ONTOLOGY_PATH):
        _ontology_cache = []
        return _ontology_cache
    try:
        with open(_ONTOLOGY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        _ontology_cache = data.get("components", [])
    except Exception as e:
        logger.warning("Could not load component ontology: %s", e)
        _ontology_cache = []
    return _ontology_cache


def _normalize_component_name(name: str) -> tuple[str, str | None]:
    """Fuzzy-match a component name to the ontology canonical form.

    Uses difflib token overlap (no extra dependencies).  Returns
    (canonical_name, maximo_asset_type) when a match >= 0.60 is found,
    otherwise returns the original name and None.

    Threshold 0.60 is conservative: 'seawater pump' vs 'Seawater Cooling Pump'
    scores ~0.73 (good match); 'deck crane' vs 'Air Compressor' scores ~0.0.
    """
    ontology = _load_component_ontology()
    if not ontology or not name:
        return name, None

    name_tokens = set(re.sub(r"[^a-z0-9 ]", " ", name.lower()).split())
    best_score = 0.0
    best_entry: dict | None = None

    for entry in ontology:
        for alias in [entry["canonical"]] + entry.get("aliases", []):
            alias_tokens = set(re.sub(r"[^a-z0-9 ]", " ", alias.lower()).split())
            if not alias_tokens:
                continue
            intersection = len(name_tokens & alias_tokens)
            union = len(name_tokens | alias_tokens)
            score = intersection / union if union else 0.0
            if score > best_score:
                best_score = score
                best_entry = entry

    if best_score >= 0.60 and best_entry:
        return best_entry["canonical"], best_entry.get("maximo_asset_type")

    # Log unmatched names for ontology expansion
    if best_score < 0.40 and name.strip():
        logger.debug("Component not in ontology (score=%.2f): %r", best_score, name)

    return name, None


def _normalize_and_validate(section: "PMSection") -> Optional["PMSection"]:
    """Apply post-extraction normalization to a single PMSection.

    Enforces rules that must hold regardless of model output:
    - Drops sections with no tasks (no usable procedure).
    - Keeps labor / criteria Damen-consistent (never "Sailing" for ILM / DLM work).
    - Normalizes the interval to the canonical Maximo value.
    - Lowers confidence when the interval could not be resolved.
    - Resets work_type to 'PM' when the model returned an invalid value.

    Returns the (mutated) section, or None if the section should be discarded.
    """
    if not section.tasks:
        logger.debug("  Dropping section (no tasks): %r", section.title or section.section_title)
        return None

    # Labor / criteria are proposed by the model from the Damen decision tree
    # (engineers confirm them in review). Only enforce the hard rule.
    if section.criteria == "Sailing" and section.labor.startswith(("ILM", "DLM")):
        section.criteria = "In port"

    # Normalize component name via ontology
    canonical, maximo_type = _normalize_component_name(section.component_name)
    if canonical != section.component_name:
        logger.info(
            "  Component normalised: %r → %r (%s)",
            section.component_name, canonical, maximo_type or "no asset type",
        )
        section.component_name = canonical

    # Normalize interval
    original = section.interval
    section.interval = _normalize_interval(original)
    if section.interval != original:
        logger.info("  Interval normalised: %r → %r", original, section.interval)

    # Lower confidence when the interval ended up as "As Required" but the manual
    # actually stated something (meaning we couldn't map it, not that it was absent).
    if section.interval == "As Required" and original.lower() not in (
        "as required", "on condition", "when necessary", "unspecified", "",
    ):
        section.confidence = min(section.confidence or 0.75, 0.45)
        mapping_note = f"Interval '{original}' could not be mapped to a Maximo value"
        existing_reason = (section.confidence_reason or "").strip()
        if existing_reason:
            # Prepend the mapping failure note so it's always visible, regardless
            # of what the model wrote; the model's reason may be completely unrelated.
            section.confidence_reason = f"{mapping_note}. {existing_reason}"
        else:
            section.confidence_reason = mapping_note

    # Enforce valid work_type
    if section.work_type not in ("PM", "CERT", "IN"):
        section.work_type = "PM"

    return section


def _procedure_fingerprint(sec: "PMSection") -> set[str]:
    """Content words identifying what a job actually does.

    Used to tell two jobs apart when they share a component and interval — the
    words that carry meaning are the verbs and equipment nouns, not the filler.
    """
    text = " ".join([sec.title or "", sec.procedure_title or "", " ".join(sec.tasks[:4])])
    words = re.findall(r"[a-z]{3,}", text.lower())
    return {w for w in words if w not in _EN_MARKERS}


# Job-class verbs, filler and generic part words stripped from a title to
# leave WHAT is maintained ('Primary Fuel Filter Element' → primary fuel filter).
_TITLE_ACTION_WORDS = frozenset("""
    adjust calibrate change check clean drain examine grease inspect lubricate
    measure megger obtain overhaul paint prime renew replace sample service
    sound survey test wash the and of for a an to manually daily
    element assembly unit complete
""".split())


def _title_object_words(title: str) -> set[str]:
    """The words of a title naming the maintained item ('engine oil level').

    Plurals are folded ('seals' → 'seal') so rewordings still match.
    """
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w
            for w in words if w not in _TITLE_ACTION_WORDS}


def _same_procedure(a: "PMSection", b: "PMSection",
                    overlap_threshold: float = 0.6) -> bool:
    """True when two jobs describe the same procedure, not merely the same
    component at the same frequency.

    A pump can legitimately have several distinct 250-hour jobs — inspect the
    seals, replace the filter, clean the bowl. Treating component+interval alone
    as the identity silently deleted all but one of them.

    With titles on both, the jobs match only when they name the same item
    ('Drain Separator' / 'Drain the Separator Manually'). A loose title-
    similarity ratio, and step overlap, used to merge different items that
    share wording — 'Examine Engine Oil Level' vs 'Examine Coolant Level',
    'Replace Secondary Fuel Filter' vs 'Replace Primary Fuel Filter Element',
    'Examine Belt' vs 'Examine Belt Tensioner' — real jobs silently lost from
    a Caterpillar C7.1 run. Losing a job is worse than showing a possible
    duplicate: the review screen marks those, and the engineer unticks them.
    """
    # Different verbatim interval statements are different schedule rows
    # (e.g. "3000 hours or 3 years" vs "3000 hours or 1 year").
    qa = re.sub(r"\s+", " ", ((a.field_excerpts or {}).get("interval") or "").lower()).strip()
    qb = re.sub(r"\s+", " ", ((b.field_excerpts or {}).get("interval") or "").lower()).strip()
    if qa and qb and qa not in qb and qb not in qa:
        return False

    ta, tb = (a.title or a.section_title or "").strip(), \
             (b.title or b.section_title or "").strip()
    if ta and tb:
        oa, ob = _title_object_words(ta), _title_object_words(tb)
        if oa and ob:
            return oa == ob
        return difflib.SequenceMatcher(None, ta.lower(), tb.lower()).ratio() >= 0.9

    fa, fb = _procedure_fingerprint(a), _procedure_fingerprint(b)
    if not fa or not fb:
        return bool(ta and tb and ta == tb)
    overlap = len(fa & fb) / min(len(fa), len(fb))
    return overlap >= overlap_threshold


def _dedup_sections(sections: list["PMSection"]) -> list["PMSection"]:
    """Remove duplicate jobs within one manual's results.

    Two jobs are duplicates only when they share a component AND an interval AND
    describe the same procedure. The more complete version (more tasks) wins;
    ties go to the first occurrence.

    Keying on component+interval alone treated every job on the same equipment at
    the same frequency as the same job, so a pump with a 250 h seal inspection,
    a 250 h filter change and a 250 h bowl clean lost two of the three.
    """
    result: list["PMSection"] = []
    # (tag, interval) → indices in `result` sharing that component and frequency
    buckets: dict[tuple[str, str], list[int]] = {}

    for sec in sections:
        key = (sec.component_tag.lower().strip(), sec.interval.lower().strip())
        match_idx = None
        for idx in buckets.get(key, []):
            if _same_procedure(sec, result[idx]):
                match_idx = idx
                break

        if match_idx is None:
            buckets.setdefault(key, []).append(len(result))
            result.append(sec)
            continue

        existing = result[match_idx]
        if len(sec.tasks) > len(existing.tasks):
            logger.info(
                "  Dedup: replaced '%s' @ %s (%d → %d tasks)",
                existing.title or existing.component_name,
                existing.interval, len(existing.tasks), len(sec.tasks),
            )
            result[match_idx] = sec
        else:
            logger.info(
                "  Dedup: dropped duplicate '%s' @ %s (%d tasks; kept %d-task version)",
                sec.title or sec.component_name,
                sec.interval, len(sec.tasks), len(existing.tasks),
            )

    return result














_KEYTERM_PATTERNS: list[re.Pattern] = [
    re.compile(r"\b(\d[\d,]*)\s*(?:running[- ]hours?|r\.?h\.?|hours?)\b", re.IGNORECASE),
    re.compile(r"\b(daily|weekly|monthly|quarterly|annually|yearly)\b", re.IGNORECASE),
    re.compile(r"\b(torque|pressure|temperature|clearance|viscosity|rpm|bar|kPa|MPa|Nm|mm|deg)\b", re.IGNORECASE),
    re.compile(r"\b([A-Z][A-Z0-9\-]{2,}(?:\s+[A-Z][A-Z0-9\-]{2,})?)\b"),  # part numbers/codes
]


def _extract_keyterms(text: str) -> list[str]:
    """Extract domain-specific key terms from text for tRAG augmentation.

    Grabs: running hour values, time-based intervals, measurement units, and
    uppercase part codes (e.g. 'DEO-ULS', 'SEP-01'). Returned terms are injected
    as a KEYTERMS block at the start of the prompt so BM25-style matching in the
    LLM's attention can surface rare technical terms.
    """
    terms: set[str] = set()
    for pattern in _KEYTERM_PATTERNS:
        for m in pattern.finditer(text):
            term = m.group(1) if m.lastindex else m.group(0)
            if 2 <= len(term) <= 30:
                terms.add(term.strip())
    return sorted(terms)[:40]   # cap at 40 to avoid bloating the prompt


def _build_user_prompt_auto(manual: ManualText, selected_text: str = "",
                            appendix_index: Optional[dict] = None,
                            equipment_class: str = "",
                            component_tag: str = "") -> str:
    """Build the manual-only prompt (no component list)."""
    text = selected_text or _smart_select_text(manual.full_text)
    text = _tag_numbered_lists(text)
    text = _annotate_section_hierarchy(text)
    if appendix_index:
        text = _resolve_cross_references(text, appendix_index)

    # tRAG term augmentation: inject domain key terms at top so the model's
    # attention is primed to recognise sparse technical vocabulary in this manual.
    keyterms = _extract_keyterms(text)
    keyterm_header = f"[KEYTERMS: {', '.join(keyterms)}]\n\n" if keyterms else ""

    # Feedback patch injection: prepend past human corrections for similar equipment
    # so the model never repeats the same extraction mistake on related manuals.
    try:
        patch_prefix = get_patch_store().build_patch_prompt(
            equipment_class=equipment_class,
            component_tag=component_tag,
        )
    except Exception:
        patch_prefix = ""

    return f"""{patch_prefix}SUPPLIER MANUAL: {manual.filename}
{'-'*60}
{keyterm_header}{text}
{'-'*60}

Identify every piece of equipment in this manual and extract ALL preventive maintenance jobs.
IMPORTANT:
- One primary recurring action at one interval = ONE job. Do not split into sub-jobs.
- If one sentence gives a task two frequencies (e.g. "periodically, and also after each operating cycle"),
  use the most frequent interval and create ONE job only.
- Every interval in a maintenance schedule or table is its own job — including rare overhaul /
  long-life intervals such as 3000, 6000 and 12000 hours. A table of products or variants with their
  own intervals (e.g. coolant types) gives one job per row and per required-maintenance action.
- Do not merge separate jobs; the engineer combines jobs during review.
- Conditional supplementary tasks (e.g. "if oil compressor, wash inside"; "if oil-free, check
  thickness") go in "damen_recommendation" of the primary job — they are NOT separate jobs.
- If this document contains only product specifications with no maintenance procedures, return [].
Maintenance schedules are often in TABLE DATA blocks — check every one.
Return a JSON array as specified."""


def extract_pm_sections_auto(
    manual_paths: list[str],
    api_key: Optional[str] = None,
    azure_endpoint: Optional[str] = None,
    azure_deployment: Optional[str] = None,
    progress_callback=None,            # Optional[Callable[[str], None]]
    translator_key: Optional[str] = None,
    translator_endpoint: Optional[str] = None,
    cancel_event=None,                 # Optional[threading.Event]
    read_errors: Optional[list] = None,  # appended to with per-file failure advice
) -> list[PMSection]:
    """
    Manual-only extraction: read each manual and let Azure OpenAI identify the equipment
    AND its preventive-maintenance sections, with no pre-supplied component list.

    This is the main extraction function — the web UI (server.py) always calls
    this one. The numbered steps in the module docstring describe what happens
    inside _process_one() for each manual.

    Args:
        manual_paths:      List of file paths to supplier manuals (PDF or TXT).
        api_key:           Azure OpenAI API key. Falls back to AZURE_OPENAI_API_KEY env var.
        azure_endpoint:    Azure OpenAI endpoint URL. Falls back to AZURE_OPENAI_ENDPOINT env var.
        azure_deployment:  Deployment name. Falls back to AZURE_DEPLOYMENT.
        progress_callback: Called with short status strings ("Reading manual 1/3…").
                           server.py stores these so the browser can poll them.
        translator_key/_endpoint: Optional Azure Translator credentials.
        cancel_event:      threading.Event; setting it stops the run (Stop button).
        read_errors:       If given, gets one {filename, reason, advice} dict per
                           manual that could not be read, for display in the UI.

    Returns:
        Flat list of PMSection objects across all manuals.
    """
    key      = api_key        or os.environ.get("AZURE_OPENAI_API_KEY", "")
    endpoint = azure_endpoint or os.environ.get("AZURE_OPENAI_ENDPOINT", "")
    deploy   = azure_deployment or os.environ.get("AZURE_OPENAI_DEPLOYMENT", AZURE_DEPLOYMENT)
    client   = _make_client(key, endpoint)

    # Reload corrections from disk so edits made since server start are picked up.
    try:
        get_patch_store().reload()
    except Exception:
        pass

    _push = progress_callback or (lambda msg, **kw: None)
    total = len(manual_paths)
    _pages_lock = threading.Lock()
    _pages_counter = {"n": 0}

    def _process_one(idx_m: int, manual_path: str) -> list[PMSection]:
        """Extract all PM jobs from a single manual (safe to run in a thread)."""
        filename = os.path.basename(manual_path)
        logger.info(f"\nProcessing manual (auto): {filename}")
        _check_cancelled(cancel_event)
        _push(f"Reading manual {idx_m}/{total}: {filename}…")

        # Text extraction is the longest silent stage (pdfplumber + Docling table
        # detection + optional OCR). Heartbeat it so a slow host is visibly slow
        # rather than indistinguishable from a hang, and report page position so
        # a large manual shows real movement.
        try:
            with _Heartbeat(_push, f"Reading {filename} ({idx_m}/{total})") as hb:
                def _page_progress(done, page_total):
                    """Update the heartbeat text with the current page number."""
                    hb.set_label(f"Reading {filename} — page {done}/{page_total}")
                manual = extract_manual_text(
                    manual_path, progress=_page_progress, cancel_event=cancel_event)
                parse_secs = hb.elapsed
        except ExtractionCancelled:
            raise
        except ManualReadError as e:
            # A specific, actionable reason (encrypted, damaged, not a PDF...).
            # Record it so the UI can say what actually happened instead of
            # falling through to "no maintenance content found".
            logger.error("  SKIP — %s", e.advice)
            _push(f"Could not read {filename}: {e.advice}")
            if read_errors is not None:
                read_errors.append({"filename": filename, "reason": e.reason,
                                    "advice": e.advice})
            return []
        except Exception as e:
            logger.error(f"  SKIP — could not read manual: {e}")
            _push(f"Could not read {filename}: {e}")
            if read_errors is not None:
                read_errors.append({"filename": filename, "reason": "unreadable",
                                    "advice": f"{filename} could not be read: {e}"})
            return []

        if parse_secs > 30:
            logger.warning(
                "  %s took %.0fs to parse. If this host is CPU- or IO-constrained, "
                "set AMD_ENABLE_DOCLING=false to skip PyTorch table detection.",
                filename, parse_secs,
            )

        with _pages_lock:
            _pages_counter["n"] += manual.total_pages
            pages_read = _pages_counter["n"]
        _push(f"Loaded {filename} — {manual.total_pages} pages "
              f"({parse_secs:.0f}s)", pages_read=pages_read)

        # Translate non-English manuals before extraction so the AI sees English text
        tr_key = (translator_key or "").strip() or os.environ.get("AZURE_TRANSLATOR_KEY", "")
        if tr_key:
            detected = _detect_language_heuristic(manual.full_text)
            if detected != "en":
                _push(f"Translating {filename} (detected language: {detected})…")
                logger.info("  Non-English detected (%s) — translating via Azure Translator", detected)
                try:
                    translated_text = _azure_translate_chunks(
                        manual.full_text, tr_key,
                        endpoint=translator_endpoint or os.environ.get("AZURE_TRANSLATOR_ENDPOINT", ""),
                        source_lang=detected,
                    )
                    manual = ManualText(
                        filename=manual.filename, filepath=manual.filepath,
                        total_pages=manual.total_pages,
                        full_text=translated_text,
                        extraction_method=manual.extraction_method + "+translated",
                        warnings=manual.warnings,
                        source_language=detected,
                    )
                    logger.info("  Translation complete — %d chars", len(manual.full_text))
                except Exception as e:
                    logger.warning("  Translation failed: %s — proceeding with original text", e)

        # Select text first so we know which pages contain PM content. A manual
        # too large for one call is split into several passes rather than having
        # its later chapters discarded; small manuals still produce one chunk.
        if len(manual.full_text) > 100_000:
            _push(f"Scanning {filename} for maintenance sections…")
            logger.info("  Manual exceeds 100k chars — running triage...")
            text_chunks = _select_text_chunks(manual.full_text, client, deploy)
        else:
            text_chunks = [_smart_select_text(manual.full_text)]
        selected_text = text_chunks[0]
        logger.info("  Selected %d chars across %d pass(es) for AI analysis",
                    sum(len(c) for c in text_chunks), len(text_chunks))
        if len(text_chunks) > 1:
            _push(f"{filename}: {len(text_chunks)} extraction passes needed "
                  f"({_estimate_extraction_cost(text_chunks)})")

        # Extract vision images from PM-relevant pages (identified from selected_text).
        # Sending images from the actual maintenance pages gives GPT far better context
        # than blindly using the first 30 pages.
        pm_page_indices = [
            int(m.group(1)) - 1   # [PAGE N] is 1-indexed; PyMuPDF is 0-indexed
            for m in re.finditer(r"\[PAGE (\d+)\]", selected_text)
            if m.group(1).isdigit()
        ]
        if not pm_page_indices:
            pm_page_indices = list(range(min(manual.total_pages, 30)))
        # Page rendering is CPU-bound and slow on small hosts — heartbeat it too.
        with _Heartbeat(_push, f"Extracting images from {filename}"):
            images_b64 = _extract_images_b64(manual_path, pm_page_indices)
            # Render complex table pages missed by Docling for the vision pass
            table_page_renders = _render_uncovered_table_pages(manual_path)

        # Build extraction context for adaptive few-shot example selection
        _manual_lang = getattr(manual, "source_language", None) or _detect_language_heuristic(manual.full_text[:2000])
        _extraction_context = {
            "equipment_class": _detect_equipment_class(manual.full_text),
            "language": _manual_lang,
            "structure": _detect_structure_type(selected_text),
        }
        logger.debug("  Extraction context: %s", _extraction_context)

        appendix_index = _build_appendix_index(manual.full_text)
        if appendix_index:
            logger.debug("  Built appendix index: %d entries", len(appendix_index))
        system = _get_system_prompt_auto(context=_extraction_context) + "\n\n" + get_guidelines_prompt()

        raw_data: list[dict] = []
        _logprob_entropy = 0.5
        n_chunks = len(text_chunks)
        for chunk_no, chunk_text in enumerate(text_chunks, start=1):
            _check_cancelled(cancel_event)
            # Stop before spending on a pass that would breach the budget rather
            # than discovering it mid-call.
            USAGE.check_budget()

            label = (f"AI analysis of {filename} ({idx_m}/{total})"
                     if n_chunks == 1
                     else f"AI analysis of {filename} — pass {chunk_no}/{n_chunks}")
            _push(label + "…")
            logger.info("  Calling Azure OpenAI (%s), pass %d/%d, %d chars...",
                        deploy, chunk_no, n_chunks, len(chunk_text))

            prompt = _build_user_prompt_auto(
                manual,
                selected_text=chunk_text,
                appendix_index=appendix_index,
                equipment_class=_extraction_context.get("equipment_class", ""),
            )
            # Images belong to the pages the FIRST pass covers; sending the same
            # ones with every pass would repeat their token cost for no gain.
            _imgs = images_b64 if chunk_no == 1 else None
            _tables = table_page_renders if chunk_no == 1 else None
            _call_meta: dict = {}
            try:
                # A large manual can keep the model busy for minutes; without a
                # heartbeat the UI cannot distinguish that from a dropped connection.
                with _Heartbeat(_push, label):
                    raw_response = _cached_ai_call(
                        client, manual_path, deploy, system, prompt,
                        images_b64=_imgs or None,
                        table_images_b64=_tables or None,
                        out_meta=_call_meta)
            except (CostLimitExceeded, ExtractionCancelled):
                raise
            except Exception as e:
                logger.error(f"  Azure OpenAI call failed: {e}")
                if raw_data:
                    # Keep what earlier passes already produced.
                    logger.warning("  Pass %d/%d failed — continuing with %d job(s) "
                                   "from earlier passes", chunk_no, n_chunks, len(raw_data))
                    break
                raise RuntimeError(
                    f"Azure OpenAI API error for '{filename}': {e}. "
                    "Check that AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT are set correctly."
                ) from e

            if chunk_no == 1:
                _logprob_entropy = _call_meta.get("logprob_entropy", 0.5)
                if _logprob_entropy != 0.5:
                    logger.debug("  Logprob entropy: %.3f", _logprob_entropy)

            chunk_jobs = _parse_claude_response(raw_response, f"{filename}#{chunk_no}")
            logger.info("  Pass %d/%d returned %d job(s)",
                        chunk_no, n_chunks, len(chunk_jobs))
            raw_data.extend(chunk_jobs)

            # A manual whose selected pages yield nothing twice running is a
            # specification sheet, not a service manual — stop paying for passes.
            if n_chunks > 2 and chunk_no >= 2 and not raw_data:
                logger.info("  No PM content in the first %d pass(es) — "
                            "skipping the remaining %d to avoid pointless spend",
                            chunk_no, n_chunks - chunk_no)
                break

        # Validate each job dict and retry once if there are fixable errors.
        all_errors = [
            (i, errs) for i, job in enumerate(raw_data)
            if (errs := _validate_job_dict(job))
        ]
        if all_errors:
            logger.info(
                "  Validation found %d of %d job(s) with errors — repairing those only",
                len(all_errors), len(raw_data),
            )
            repaired_indices = [i for i, _ in all_errors]
            correction_prompt = _build_correction_prompt(
                raw_data, all_errors, manual_name=filename)
            try:
                retry_response = _cached_ai_call(
                    client, manual_path + ":retry", deploy, system, correction_prompt,
                    images_b64=None)
                retry_data = _parse_claude_response(retry_response, filename + ":retry")
                if retry_data:
                    # Splice repairs back in; replacing the whole list would
                    # discard every job that had validated correctly.
                    raw_data = _merge_corrected_jobs(
                        raw_data, retry_data, repaired_indices)
                    logger.info("  Repaired %d job(s); %d total retained",
                                len(retry_data), len(raw_data))
            except Exception as e:
                logger.warning("  Retry call failed (%s) — using original response", e)

        logger.info(f"  Model returned {len(raw_data)} PM section objects")
        for _d in raw_data:
            logger.info(f"    [{_d.get('component_tag','?')}] title={_d.get('title','?')!r} "
                        f"source_pages={_d.get('source_pages','')!r} tasks={len(_d.get('tasks',[]))}")
        if raw_data:
            _push(f"Found {len(raw_data)} maintenance job(s) in {filename}")
        else:
            logger.warning(f"  No PM jobs found in {filename} — likely a specification sheet")
            _push(f"No PM content found in {filename} (may be a product spec sheet — skipping)")

        # Turn each raw job dict from the AI into a PMSection. (This mirrors
        # _build_pmsection() but also fills per-field page refs and figures.)
        manual_sections: list[PMSection] = []
        _manual_images_extracted = 0   # per-manual image count cap
        _MAX_IMAGES_PER_MANUAL = 6     # at most 6 pages worth of images per manual
        # Open the PDF once and lend it to every section's figure extraction
        # rather than re-opening the file for each job.
        _fig_doc = _open_pdf_for_figures(manual_path)
        for i, item in enumerate(raw_data):
            try:
                tag   = str(item.get("component_tag", "")).strip() or f"EQ-{i+1:02d}"
                title = str(item.get("title", "")).strip()
                raw_exc = str(item.get("raw_excerpt", ""))[:1000]
                pages = str(item.get("source_pages", "")).strip()
                if not pages:
                    pages = _infer_source_page(
                        manual.full_text, raw_exc, str(item.get("section_title", "")))
                raw_tasks = [str(t) for t in item.get("tasks", [])]
                _valid_step_types = {"SAFETY_PREREQUISITE", "PREPARATORY", "PROCEDURE_STEP", "VERIFICATION"}
                _raw_st = item.get("step_types", [])
                if isinstance(_raw_st, list):
                    _coerced_st = [
                        (str(s).upper().strip() if str(s).upper().strip() in _valid_step_types
                         else "PROCEDURE_STEP")
                        for s in _raw_st
                    ]
                    if len(_coerced_st) < len(raw_tasks):
                        _coerced_st += ["PROCEDURE_STEP"] * (len(raw_tasks) - len(_coerced_st))
                    _coerced_st = _coerced_st[:len(raw_tasks)]
                else:
                    _coerced_st = ["PROCEDURE_STEP"] * len(raw_tasks)

                _valid_iso = {"electrical", "hydraulic", "pneumatic", "mechanical", "thermal"}
                _iso_raw = str(item.get("isolation_type", "")).lower().strip()
                _iso_type = _iso_raw if _iso_raw in _valid_iso else ""

                section = PMSection(
                    component_tag      = tag,
                    component_name     = str(item.get("component_name", "")).strip() or "Unspecified equipment",
                    supplier           = str(item.get("supplier", "")).strip(),
                    source_manual      = filename,
                    section_title      = str(item.get("section_title", "")).strip(),
                    interval           = str(item.get("interval", "")).strip() or "Unspecified",
                    tasks              = raw_tasks,
                    step_types         = _coerced_st,
                    requires_isolation = bool(item.get("requires_isolation", False)),
                    isolation_type     = _iso_type,
                    phase_1_interval   = str(item.get("phase_1_interval", "")).strip(),
                    interval_conjunction = str(item.get("interval_conjunction", "")).strip(),
                    safety_notes       = str(item.get("safety_notes", "")).strip(),
                    cautions           = str(item.get("cautions", "")).strip(),
                    notes              = str(item.get("notes", "")).strip(),
                    tools_required     = str(item.get("tools_required", "")).strip(),
                    estimated_duration = str(item.get("estimated_duration", "")).strip(),
                    work_type          = str(item.get("work_type", "PM")).strip() or "PM",
                    damen_recommendation = str(item.get("damen_recommendation", "")).strip(),
                    spare_parts        = [p for p in item.get("spare_parts", []) if isinstance(p, dict)],
                    raw_excerpt        = raw_exc,
                    title              = title,
                    procedure_title    = str(item.get("procedure_title", "")).strip() or title or "Procedure",
                    labor              = str(item.get("labor", "")).strip(),
                    criteria           = str(item.get("criteria", "")).strip(),
                    source_pages       = pages,
                )
                # Blend model self-rating with multi-signal heuristic (ExtractConf,
                # Feature 1). Model confidence alone is frequently overinflated.
                section.confidence = _compute_confidence(
                    section, item, logprob_entropy=_logprob_entropy)
                section.confidence_reason = str(item.get("confidence_reason", "")).strip()
                if section.tasks:
                    # Infer per-field source pages.
                    fp: dict[str, str] = {}
                    _raw = raw_exc
                    _sec_title = str(item.get("section_title", ""))
                    _p_tasks = _infer_source_page(manual.full_text, _raw, _sec_title)
                    if _p_tasks:
                        fp["tasks"] = _p_tasks
                    for _fn, _txt in [
                        ("safety_notes",   section.safety_notes),
                        ("cautions",       section.cautions),
                        ("notes",          section.notes),
                        ("tools_required", section.tools_required),
                        ("spare_parts",    section.spare_parts[0].get("description", "") if section.spare_parts else ""),
                    ]:
                        if not _txt:
                            continue
                        _p = _infer_source_page(manual.full_text, _txt, _raw, _sec_title)
                        if _p:
                            fp[_fn] = _p
                    section.field_pages = fp
                    fq = item.get("field_source_quotes", {})
                    if isinstance(fq, dict):
                        section.field_excerpts = {
                            k: str(v)[:400] for k, v in fq.items()
                            if isinstance(v, str) and v.strip()
                        }
                    if section.source_pages and _manual_images_extracted < _MAX_IMAGES_PER_MANUAL:
                        imgs = _extract_page_images_for_section(
                            manual_path, section.source_pages,
                            max_images=min(3, _MAX_IMAGES_PER_MANUAL - _manual_images_extracted),
                            doc=_fig_doc)
                        section.figure_b64 = imgs
                        _manual_images_extracted += len(imgs)

                    # Tables and drawings the procedure refers to (valve settings,
                    # the P&ID and its valve/item list) — placed after the step
                    # that refers to them, like a Damen job plan.
                    section.tables = _anchor_to_steps(section.tasks, _clean_tables(item.get("tables")))
                    for ref in _anchor_to_steps(section.tasks, _clean_figure_refs(item.get("figures"))):
                        fig = _render_drawing_figure(_fig_doc, ref["page"])
                        if fig:
                            fig.update(caption=ref["caption"], after_step=ref["after_step"])
                            section.figure_b64 = list(section.figure_b64) + [fig]

                    # Propagate source language so the frontend can flag non-English quotes.
                    section.source_language = manual.source_language

                    # Grounding verification: check that extracted quotes exist in source.
                    # Reduces confidence by 0.15 when no quote can be found.
                    section.grounding_verified = _verify_grounding(section, manual.full_text)
                    if section.grounding_verified is False:
                        section.confidence = max(0.0, round(section.confidence - 0.15, 2))
                        logger.debug(
                            "  [%s] Grounding unverified — confidence reduced to %.2f",
                            section.component_tag, section.confidence,
                        )

                    manual_sections.append(section)
            except Exception as e:
                logger.warning(f"  Could not parse PM item: {e} | item: {item}")

        # Drawings whose lettering is drawn as lines (outlined-text P&IDs) or
        # scanned have an empty text layer, so the extraction above never saw
        # them or their valve/item lists. Read them with vision and attach
        # them to the jobs that use their item numbers (agent/drawings.py).
        if _fig_doc is not None and any(
                _drawings.section_mentions_drawing_items(s) for s in manual_sections):
            try:
                with _Heartbeat(_push, f"Reading drawings in {filename}"):
                    _read = _drawings.read_textless_drawings(_fig_doc, manual_path, client, deploy)
                if _read:
                    _n = _drawings.attach_drawings(manual_sections, _read)
                    logger.info("  Attached %d drawing(s) to %d job(s)", len(_read), _n)
            except (CostLimitExceeded, ExtractionCancelled):
                _close_quietly(_fig_doc)
                raise
            except Exception as exc:
                logger.warning("  Drawing read skipped: %s", exc)

        _close_quietly(_fig_doc)

        # Normalize fields and remove intra-manual duplicates
        normalized = [
            s for s in (_normalize_and_validate(s) for s in manual_sections)
            if s is not None
        ]
        deduped = _dedup_sections(normalized)
        if len(deduped) < len(normalized):
            logger.info(
                "  %d duplicate job(s) removed by dedup for %s",
                len(normalized) - len(deduped), filename,
            )

        # LLM-as-judge: cheap second-pass quality review
        _check_cancelled(cancel_event)
        if deduped:
            logger.info("  Running judge pass on %d job(s)…", len(deduped))
            _run_judge_pass(client, deploy, deduped)
            flagged = sum(1 for s in deduped if s.judge_flags)
            if flagged:
                logger.info("  Judge flagged %d job(s) for review", flagged)

            # Coherence check: run structural + logical agents on judge-flagged or
            # low-confidence sections to auto-correct step ordering issues.
            # Costs 2-3 calls per section, so it is capped and spent on the jobs
            # least likely to be right.
            coherence_candidates = [
                s for s in deduped
                if (s.judge_flags and len(s.judge_flags) >= 1)
                or (s.confidence is not None and s.confidence < 0.65)
            ]
            cap = CONFIG.max_coherence_sections
            if coherence_candidates and cap:
                coherence_candidates.sort(key=lambda s: (s.confidence or 0.0))
                if len(coherence_candidates) > cap:
                    logger.info(
                        "  Coherence check capped at %d of %d candidate(s) "
                        "(lowest confidence first; raise AMD_MAX_COHERENCE_SECTIONS "
                        "to check more at ~3 extra calls each)",
                        cap, len(coherence_candidates),
                    )
                    coherence_candidates = coherence_candidates[:cap]

                logger.info("  Running coherence check on %d section(s)…",
                            len(coherence_candidates))
                _push(f"Quality-checking {len(coherence_candidates)} job(s) in {filename}…")
                # Independent per section — run them concurrently, bounded by the
                # configured worker count so a large batch cannot burst into a
                # rate limit.
                c_workers = max(1, min(CONFIG.max_workers, len(coherence_candidates)))
                with ThreadPoolExecutor(max_workers=c_workers) as pool:
                    list(pool.map(lambda s: _run_coherence_check(s, client, deploy),
                                  coherence_candidates))
            elif coherence_candidates:
                logger.info("  Coherence check disabled (AMD_MAX_COHERENCE_SECTIONS=0)")

        return deduped

    # Process manuals — concurrently when there are several and workers > 1.
    workers = max(1, min(CONFIG.max_workers, total))
    results: list[list[PMSection]] = [[] for _ in range(total)]
    if workers > 1 and total > 1:
        logger.info(f"Extracting {total} manuals with {workers} parallel worker(s)")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_process_one, idx, path): idx - 1
                for idx, path in enumerate(manual_paths, 1)
            }
            for fut, slot in futures.items():
                results[slot] = fut.result()   # re-raises worker exceptions
    else:
        for idx, path in enumerate(manual_paths, 1):
            results[idx - 1] = _process_one(idx, path)

    all_sections: list[PMSection] = [s for group in results for s in group]

    # Cross-manual synthesis: in auto mode, tags are generated independently per manual
    # so we group by normalised component name instead.
    _check_cancelled(cancel_event)
    if len(manual_paths) > 1 and all_sections:
        logger.info("\nRunning cross-manual synthesis pass (auto)...")
        _push("Synthesising across multiple manuals…")
        all_sections = _cross_manual_synthesis(all_sections, client, deploy, group_by_tag=False)

    logger.info(f"\nTotal PM sections extracted (auto): {len(all_sections)}")
    return all_sections


# ── Quick smoke-test ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from agent.step1_parse_excel import parse_excel

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    comps   = parse_excel("input/vessel_components.xlsx")
    manuals = [
        os.path.join("input/manuals", f)
        for f in os.listdir("input/manuals")
        if f.endswith((".pdf", ".txt"))
    ]

    sections = extract_pm_sections(manuals, comps)
    for s in sections[:3]:
        print(f"\n{s.component_tag} | {s.interval}")
        print(f"  Manual: {s.source_manual}")
        for t in s.tasks[:3]:
            print(f"  - {t}")
