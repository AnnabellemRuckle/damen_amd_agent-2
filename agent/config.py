"""
agent/config.py
===============
Centralized runtime configuration for the Damen AMD agent.

All environment-derived settings live here so the rest of the codebase reads a
single `Config` object instead of scattered `os.environ.get(...)` calls. Load
once with `Config.load()` (it also reads a local `.env` if python-dotenv is
installed). See `.env.example` for the full list of variables.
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
    max_completion_tokens: int = 8192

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
    # Reject uploads larger than this (MB). 0 = no limit. Very large manuals can
    # exhaust memory on a small host before producing anything.
    max_upload_mb: int = 0

    # ── Guidelines source ────────────────────────────────────────────────────
    guidelines_path: str = ""

    def __post_init__(self):
        if not self.cache_dir:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            self.cache_dir = os.path.join(root, ".cache", "amd")

    @classmethod
    def load(cls, **overrides) -> "Config":
        """Build a Config from environment variables, applying any overrides."""
        cfg = cls(
            api_key=os.environ.get("AZURE_OPENAI_API_KEY", ""),
            endpoint=os.environ.get("AZURE_OPENAI_ENDPOINT", ""),
            deployment=os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1"),
            max_completion_tokens=_env_int("AZURE_OPENAI_MAX_TOKENS", 8192),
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
            max_upload_mb=_env_int("AMD_MAX_UPLOAD_MB", 0),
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
