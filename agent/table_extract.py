"""
agent/table_extract.py
Docling/TRivia-style VLM table extraction (Feature 1, Round 6).

Uses IBM Docling (TableFormer trained on 81,000 pages) to detect table
bounding boxes per page and reconstruct cell-level structure including:
  - Merged cells (row_span, col_span)
  - Spanning header rows
  - Borderless and multi-column layout tables

This fixes the root cause of table misses in structured manuals (Caterpillar,
Wartsila, MAN B&W) where pdfplumber linearizes merged cells into garbage.

Pipeline:
  1. Run Docling on the PDF (TableFormer only, OCR disabled — text layer exists).
  2. Build a page-number -> list-of-formatted-tables mapping.
  3. Caller (step2_analyze_manuals._extract_text_pdfplumber) uses Docling tables
     for pages where Docling found structured tables, and pdfplumber's extract_tables
     as fallback for pages where Docling found nothing.

Requires: pip install docling (already installed as of 2026-07-16).

Where it fits:
    OPTIONAL helper for step 2. The only caller is
    agent/step2_analyze_manuals.py (a memoised wrapper around
    extract_tables_docling). If Docling is not installed, or
    AMD_ENABLE_DOCLING=false, everything here quietly returns an empty dict and
    step 2 uses pdfplumber's tables instead — the pipeline still works, it just
    reads complex merged-cell tables less accurately.

    Docling is NOT in requirements.txt on purpose: it pulls in PyTorch (~2 GB).
    It lives in requirements-optional.txt. See docs/AZURE_APP_SERVICE.md.
"""

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# ── Lazy initialization helpers ───────────────────────────────────────────────

_converter_cache: Optional[object] = None   # DocumentConverter singleton
_converter_failed = False                   # True once init has failed — don't retry


def _get_converter():
    """Return a cached DocumentConverter configured for table-structure-only mode.

    Returns None when Docling is not installed or cannot be initialised. The
    failure is remembered so an environment without Docling does not re-attempt
    (and re-log) the import on every page of every manual.
    """
    global _converter_cache, _converter_failed
    if _converter_cache is not None:
        return _converter_cache
    if _converter_failed:
        return None
    try:
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling.datamodel.pipeline_options import PdfPipelineOptions

        pipeline_options = PdfPipelineOptions()
        pipeline_options.do_ocr = False           # PDF has a text layer — no OCR needed
        pipeline_options.do_table_structure = True
        pipeline_options.do_picture_classification = False
        pipeline_options.do_picture_description = False

        _converter_cache = DocumentConverter(
            format_options={"pdf": PdfFormatOption(pipeline_options=pipeline_options)}
        )
        logger.debug("DoclingTableExtractor: converter initialized (TableFormer mode)")
        return _converter_cache
    except Exception as exc:
        _converter_failed = True
        logger.info(
            "DoclingTableExtractor unavailable (%s) — falling back to pdfplumber "
            "tables. Install with: pip install docling", exc,
        )
        return None


# ── Table cell grid reconstruction ───────────────────────────────────────────

def _table_to_rows(table_item) -> list[list[str]]:
    """Convert a Docling TableItem to a row-major list[list[str]].

    Handles row_span / col_span by repeating the cell text in the spanned
    positions, which is the same behaviour as merging cells in a HTML table.
    The result is a rectangular grid where every cell has a value.
    """
    cells = table_item.data.table_cells
    if not cells:
        return []

    n_rows = table_item.data.num_rows
    n_cols = table_item.data.num_cols
    if n_rows <= 0 or n_cols <= 0:
        return []

    # Initialise grid with empty strings.
    grid: list[list[str]] = [[""] * n_cols for _ in range(n_rows)]

    # Each Docling cell knows the rectangle of grid positions it covers
    # (start inclusive, end exclusive). Paint its text into every position.
    for cell in cells:
        r0 = cell.start_row_offset_idx
        r1 = cell.end_row_offset_idx
        c0 = cell.start_col_offset_idx
        c1 = cell.end_col_offset_idx
        text = (cell.text or "").strip()
        for r in range(r0, min(r1, n_rows)):
            for c in range(c0, min(c1, n_cols)):
                if 0 <= r < n_rows and 0 <= c < n_cols:
                    grid[r][c] = text

    return grid


def _rows_to_table_block(rows: list[list[str]]) -> str:
    """Format a row-major grid as a pipe-delimited TABLE DATA block.

    Matches the format produced by _format_table_with_headers in step2 so
    the LLM sees a consistent table format regardless of extraction path.
    """
    if not rows:
        return ""
    # Header row (first row) — use column labels if they look like headers.
    header = rows[0]
    col_count = len(header)
    lines: list[str] = []
    header_line = " | ".join(cell if cell else "--" for cell in header)
    lines.append(header_line)
    lines.append("-" * min(len(header_line), 120))

    for row in rows[1:]:
        # Pad row to match column count.
        padded = list(row) + [""] * max(0, col_count - len(row))
        cell_strs = [cell if cell else "--" for cell in padded[:col_count]]
        lines.append(" | ".join(cell_strs))

    return "\n".join(lines)


# ── Main extraction function ──────────────────────────────────────────────────

def extract_tables_docling(pdf_path: str) -> dict[int, list[str]]:
    """Extract and reconstruct table structures from a PDF using Docling.

    Returns a mapping of {1-based page number: list of formatted table strings}.
    Empty dict is returned if Docling is unavailable, PDF has no tables, or
    extraction fails (caller falls back to pdfplumber tables).

    Args:
        pdf_path: Absolute path to the PDF file.
    """
    result: dict[int, list[str]] = {}
    converter = _get_converter()
    if converter is None:
        return result

    try:
        conv_result = converter.convert(pdf_path)
        doc = conv_result.document
    except Exception as exc:
        logger.warning("DoclingTableExtractor: conversion failed for %s: %s", pdf_path, exc)
        return result

    tables = list(doc.tables)
    if not tables:
        return result

    n_found = 0
    for table in tables:
        try:
            # Provenance gives 1-based page number.
            if not table.prov:
                continue
            page_no = table.prov[0].page_no  # 1-based
            rows = _table_to_rows(table)
            if not rows or len(rows) < 2:  # need at least header + 1 data row
                continue
            formatted = _rows_to_table_block(rows)
            if not formatted.strip():
                continue
            result.setdefault(page_no, []).append(formatted)
            n_found += 1
        except Exception as exc:
            logger.debug("DoclingTableExtractor: failed on one table: %s", exc)

    if n_found:
        logger.info(
            "DoclingTableExtractor: reconstructed %d table(s) across %d page(s) in %s",
            n_found, len(result), os.path.basename(pdf_path),
        )
    return result
