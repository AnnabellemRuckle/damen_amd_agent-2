"""
agent/config.py
===============
Centralized runtime configuration for the Damen AMD agent.

All environment-derived settings live here so the rest of the codebase reads a
single `Config` object instead of scattered `os.environ.get(...)` calls. Load
once with `Config.load()` (it also reads a local `.env` if python-dotenv is
installed). See `.env.example` for the full list of variables.

Where it fits:
    Almost every module imports the module-level `CONFIG` instance created at
    the bottom of this file (step2_analyze_manuals, guidelines, jobplans,
    table_extract, flowchart_extract, server, ...). Because CONFIG is built at
    import time, changes to `.env` only take effect after restarting the
    server / CLI. server.py prints the resolved values at startup (the
    "Damen AMD agent runtime" block) and exposes them on GET /api/health.

To add a new setting: add a field to `Config`, read it in `Config.load()`, and
document it in `.env.example`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, asdict

# Load a local .env once, if available, before reading os.environ.
try:  # pragma: no cover - trivial
    from dotenv import load_dotenv
    load_dotenv()
except Exception:  # pragma: no cover
    pass


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    """Resolved configuration for a run. Prefer `Config.load()` over the ctor."""

    # ── Azure OpenAI ─────────────────────────────────────────────────────────
    api_key: str = ""
    endpoint: str = ""
    deployment: str = "gpt-4.1"
    # Reasoning models count their reasoning against this budget, so a value
    # tuned for a plain completion model truncates the JSON and silently
    # loses jobs. Measured: a 24-job manual used 7.3k of an 8k ceiling.
    max_completion_tokens: int = 16384

    # ── Azure Translator (optional) ──────────────────────────────────────────
    translator_key: str = ""
    translator_endpoint: str = ""

    # ── Cost telemetry (USD per 1,000 tokens) ────────────────────────────────
    price_input_per_1k: float = 0.002
    price_output_per_1k: float = 0.008
    # Abort a run before exceeding this estimated spend (USD). 0 = no limit.
    max_cost_usd: float = 0.0

    # ── Performance / robustness ─────────────────────────────────────────────
    max_workers: int = 4          # parallel manuals during extraction
    cache_enabled: bool = True    # reuse AI results for unchanged manuals
    cache_dir: str = ""           # defaults to <project_root>/.cache/amd
    # Docling runs a PyTorch table-detection model. It markedly improves complex
    # merged-cell tables, but on first use it downloads ~500 MB of weights and
    # needs real CPU. On small/constrained hosts (e.g. an Azure App Service B1,
    # where $HOME is a network share) it can dominate or stall the run. Set
    # AMD_ENABLE_DOCLING=false there to fall back to pdfplumber tables.
    enable_docling: bool = True
    # Seconds between "still working" heartbeats during long parsing stages.
    heartbeat_seconds: float = 5.0
    # Vector-flowchart detection scans the whole document before any text is
    # extracted. Skip it on documents longer than this (0 = never skip).
    flowchart_max_pages: int = 250

    # ── Figures embedded in generated job plans ──────────────────────────────
    # Embed genuine diagrams/photos found on the source pages.
    embed_figures: bool = True
    # When a source page has no embedded diagram, the extractor can render the
    # WHOLE PAGE as an image. That puts a screenshot of a supplier manual page
    # into the Damen job plan, which is noise (and reproduces third-party
    # material wholesale), so it is off by default.
    embed_page_renders: bool = False

    # ── Cost ceilings ────────────────────────────────────────────────────────
    # A manual larger than the per-call text budget is extracted in several
    # passes so its later chapters are not simply discarded. Each pass repeats
    # the ~11.6k-token system prompt, so this is a hard cap on spend per manual:
    # 1 = previous behaviour (one call, later content dropped).
    # Default 5 covers a ~1200-page manual; each pass costs about $0.073.
    max_extraction_chunks: int = 5
    # Triage reads page headings across the whole document to find the
    # maintenance pages. Each chunk is a cheap call (~$0.013), but on a very
    # large manual they add up, so the number is capped too. Chunks containing
    # no maintenance vocabulary are skipped locally for free before this applies.
    max_triage_chunks: int = 8
    # The coherence check costs 2-3 calls PER job and was previously unbounded —
    # 40 flagged jobs meant 120 extra calls. Only the least confident jobs are
    # checked. 0 disables the pass entirely.
    max_coherence_sections: int = 8
    # LOTO / isolation is covered by the Damen safety guidelines that the DAMEN
    # General Warning already points to (AMD engineer feedback), so job plans no
    # longer add their own "Isolation Required (LOTO)" section or step labels.
    # Set true to bring them back.
    include_loto: bool = False
    # Reject uploads larger than this (MB). 0 = no limit. Very large manuals can
    # exhaust memory on a small host before producing anything.
    max_upload_mb: int = 0

    # ── Durable output ───────────────────────────────────────────────────────
    # Generated job plans used to live only in a temp directory with a 24-hour
    # TTL, so download links died on restart and there was no record of what had
    # been produced. Output is written here instead and survives both.
    output_dir: str = ""          # defaults to <project_root>/output/sessions
    # Keep at most this many past runs on disk (0 = keep everything).
    output_keep_runs: int = 200

    # ── Guidelines source ────────────────────────────────────────────────────
    guidelines_path: str = ""

    def __post_init__(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if not self.cache_dir:
            self.cache_dir = os.path.join(root, ".cache", "amd")
        if not self.output_dir:
            self.output_dir = os.path.join(root, "output", "sessions")

    @classmethod
    def load(cls, **overrides) -> "Config":
        """Build a Config from environment variables, applying any overrides."""
        cfg = cls(
            api_key=os.environ.get("AZURE_OPENAI_API_KEY", ""),
            endpoint=os.environ.get("AZURE_OPENAI_ENDPOINT", ""),
            deployment=os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1"),
            max_completion_tokens=_env_int("AZURE_OPENAI_MAX_TOKENS", 16384),
            translator_key=os.environ.get("AZURE_TRANSLATOR_KEY", ""),
            translator_endpoint=os.environ.get("AZURE_TRANSLATOR_ENDPOINT", ""),
            price_input_per_1k=_env_float("AZURE_OPENAI_PRICE_INPUT", 0.002),
            price_output_per_1k=_env_float("AZURE_OPENAI_PRICE_OUTPUT", 0.008),
            max_cost_usd=_env_float("AMD_MAX_COST_USD", 0.0),
            max_workers=_env_int("AMD_MAX_WORKERS", 4),
            cache_enabled=_env_bool("AMD_CACHE_ENABLED", True),
            cache_dir=os.environ.get("AMD_CACHE_DIR", ""),
            enable_docling=_env_bool("AMD_ENABLE_DOCLING", True),
            heartbeat_seconds=_env_float("AMD_HEARTBEAT_SECONDS", 5.0),
            flowchart_max_pages=_env_int("AMD_FLOWCHART_MAX_PAGES", 250),
            embed_figures=_env_bool("AMD_EMBED_FIGURES", True),
            embed_page_renders=_env_bool("AMD_EMBED_PAGE_RENDERS", False),
            max_upload_mb=_env_int("AMD_MAX_UPLOAD_MB", 0),
            max_extraction_chunks=max(1, _env_int("AMD_MAX_EXTRACTION_CHUNKS", 5)),
            max_triage_chunks=max(1, _env_int("AMD_MAX_TRIAGE_CHUNKS", 8)),
            max_coherence_sections=max(0, _env_int("AMD_MAX_COHERENCE_SECTIONS", 8)),
            include_loto=_env_bool("AMD_INCLUDE_LOTO", False),
            output_dir=os.environ.get("AMD_OUTPUT_DIR", ""),
            output_keep_runs=_env_int("AMD_OUTPUT_KEEP_RUNS", 200),
            guidelines_path=os.environ.get("DAMEN_GUIDELINES_PATH", ""),
        )
        for k, v in overrides.items():
            if v is not None and hasattr(cfg, k):
                setattr(cfg, k, v)
        return cfg

    def to_dict(self, redact: bool = True) -> dict:
        d = asdict(self)
        if redact:
            for secret in ("api_key", "translator_key"):
                if d.get(secret):
                    d[secret] = "***"
        return d


# A process-wide default, loaded from the environment at import time.
CONFIG = Config.load()
