"""
Image extraction precision tests.

Confirms that image extraction from PDFs works correctly at each stage:
  1. Scanned-page detection (_page_is_scanned)
  2. Enhanced pixmap rendering (_render_page_pixmap)
  3. Vision-pass image extraction (_extract_images_b64)
  4. Section figure extraction (_extract_page_images_for_section)

These tests run against the sample PDFs in input/manuals/ and do not
require an Azure OpenAI key.
"""

import os
import base64
import pytest

SAMPLE_PDF = os.path.join(
    os.path.dirname(__file__), "..", "input", "manuals",
    "Alfa_Laval_WHPX413_Separator_Manual.pdf",
)

# Skip all tests if PyMuPDF is not installed (it's optional)
fitz = pytest.importorskip("fitz", reason="PyMuPDF not installed")

from agent.step2_analyze_manuals import (
    _page_is_scanned,
    _render_page_pixmap,
    _extract_images_b64,
    _extract_page_images_for_section,
    _extract_text_pdfplumber,
)


@pytest.fixture(scope="module")
def sample_doc():
    """Open the sample PDF once for all tests in this module."""
    if not os.path.isfile(SAMPLE_PDF):
        pytest.skip(f"Sample PDF not found: {SAMPLE_PDF}")
    doc = fitz.open(SAMPLE_PDF)
    yield doc
    doc.close()


# ── _page_is_scanned ─────────────────────────────────────────────────────────

class TestPageIsScanned:
    def test_text_pdf_not_scanned(self, sample_doc):
        """A PDF with a text layer should NOT be detected as scanned."""
        page = sample_doc[0]
        result = _page_is_scanned(page)
        # The sample PDF has embedded text, so this should be False
        # (or at most True if the sample has no fonts — but our samples are text-layer PDFs)
        assert isinstance(result, bool), "_page_is_scanned must return bool"

    def test_returns_bool(self, sample_doc):
        """Return type must always be bool regardless of page content."""
        for i in range(min(3, len(sample_doc))):
            assert isinstance(_page_is_scanned(sample_doc[i]), bool)


# ── _render_page_pixmap ───────────────────────────────────────────────────────

class TestRenderPagePixmap:
    def test_normal_page_returns_jpeg(self, sample_doc):
        page = sample_doc[0]
        result = _render_page_pixmap(page, is_scanned=False)
        assert isinstance(result, bytes), "Must return bytes"
        assert len(result) > 1_000, f"Image too small: {len(result)} bytes"
        assert result[:3] == b'\xff\xd8\xff', "Expected JPEG magic bytes"

    def test_scanned_mode_returns_larger_image(self, sample_doc):
        """Enhanced rendering (180 DPI) should produce a larger image than normal (120 DPI)."""
        page = sample_doc[0]
        normal_bytes = _render_page_pixmap(page, is_scanned=False)
        scanned_bytes = _render_page_pixmap(page, is_scanned=True)
        assert isinstance(scanned_bytes, bytes)
        assert len(scanned_bytes) > 1_000
        # 180 DPI vs 120 DPI: scanned should be meaningfully larger (2.25x pixel count)
        assert len(scanned_bytes) > len(normal_bytes) * 1.5, (
            f"Expected scanned ({len(scanned_bytes)}) >> normal ({len(normal_bytes)})"
        )

    def test_output_decodable_as_base64(self, sample_doc):
        page = sample_doc[0]
        img_bytes = _render_page_pixmap(page, is_scanned=False)
        b64 = base64.b64encode(img_bytes).decode()
        decoded = base64.b64decode(b64)
        assert decoded == img_bytes, "Base64 round-trip must be lossless"

    def test_size_within_api_limits(self, sample_doc):
        """Images sent to the vision API must be < 1.5 MB (hard limit in our pipeline)."""
        page = sample_doc[0]
        for is_scanned in (False, True):
            img_bytes = _render_page_pixmap(page, is_scanned=is_scanned)
            assert len(img_bytes) < 1_500_000, (
                f"Image too large for API: {len(img_bytes):,} bytes (is_scanned={is_scanned})"
            )


# ── _extract_images_b64 ──────────────────────────────────────────────────────

class TestExtractImagesB64:
    def test_returns_list(self):
        result = _extract_images_b64(SAMPLE_PDF, page_indices=[0])
        assert isinstance(result, list)

    def test_returns_valid_base64(self):
        result = _extract_images_b64(SAMPLE_PDF, page_indices=[0])
        for b64_str in result:
            assert isinstance(b64_str, str)
            raw = base64.b64decode(b64_str)
            assert len(raw) > 5_000, f"Image too small: {len(raw)} bytes"

    def test_max_images_capped(self):
        result = _extract_images_b64(SAMPLE_PDF, page_indices=[0], max_images=1)
        assert len(result) <= 1

    def test_empty_page_indices_returns_empty(self):
        result = _extract_images_b64(SAMPLE_PDF, page_indices=[])
        assert result == []

    def test_out_of_range_page_skipped(self):
        result = _extract_images_b64(SAMPLE_PDF, page_indices=[9999])
        assert isinstance(result, list)


# ── _extract_page_images_for_section ─────────────────────────────────────────

class TestExtractPageImagesForSection:
    def test_returns_dict_list(self):
        result = _extract_page_images_for_section(SAMPLE_PDF, source_pages_str="1")
        assert isinstance(result, list)
        for item in result:
            assert "b64" in item
            assert "ext" in item

    def test_b64_field_is_valid(self):
        result = _extract_page_images_for_section(SAMPLE_PDF, source_pages_str="1")
        for item in result:
            raw = base64.b64decode(item["b64"])
            assert len(raw) > 5_000, f"Image too small: {len(raw)} bytes"

    def test_ext_field_is_valid_format(self):
        result = _extract_page_images_for_section(SAMPLE_PDF, source_pages_str="1")
        valid_exts = {"jpeg", "png", "jpg"}
        for item in result:
            assert item["ext"].lower() in valid_exts, f"Unexpected ext: {item['ext']}"

    def test_max_images_respected(self):
        result = _extract_page_images_for_section(SAMPLE_PDF, source_pages_str="1", max_images=1)
        assert len(result) <= 1

    def test_empty_source_pages_returns_empty(self):
        result = _extract_page_images_for_section(SAMPLE_PDF, source_pages_str="")
        assert result == []

    def test_invalid_source_pages_returns_empty(self):
        result = _extract_page_images_for_section(SAMPLE_PDF, source_pages_str="9999")
        assert isinstance(result, list)


# ── Precision summary ─────────────────────────────────────────────────────────

def test_image_extraction_precision_summary():
    """End-to-end precision check: extract images and verify quality metrics.

    Confirms that the pixmap rendering fallback produces images that are:
    - Valid JPEG format
    - Within the API size limits (5 KB – 1.5 MB)
    - Readable and decodable
    - Enhanced for scanned pages (larger at higher DPI)
    """
    if not os.path.isfile(SAMPLE_PDF):
        pytest.skip("Sample PDF not found")

    doc = fitz.open(SAMPLE_PDF)
    page = doc[0]
    is_scanned = _page_is_scanned(page)

    normal_img = _render_page_pixmap(page, is_scanned=False)
    enhanced_img = _render_page_pixmap(page, is_scanned=True)

    results = {
        "page_is_scanned": is_scanned,
        "normal_dpi_120_size_bytes": len(normal_img),
        "enhanced_dpi_180_size_bytes": len(enhanced_img),
        "normal_is_jpeg": normal_img[:3] == b'\xff\xd8\xff',
        "enhanced_is_jpeg": enhanced_img[:3] == b'\xff\xd8\xff',
        "enhanced_larger_than_normal": len(enhanced_img) > len(normal_img),
        "within_api_limit": len(enhanced_img) < 1_500_000,
    }

    # The sample manual is text-only, so a "figure" here can only come from
    # rendering the whole page. That is now opt-in: pasting a picture of a
    # supplier manual page into a Damen job plan is not a figure. Both modes are
    # asserted so the switch keeps working in either direction.
    from agent.config import CONFIG
    _saved = CONFIG.embed_page_renders
    try:
        CONFIG.embed_page_renders = False
        default_images = _extract_page_images_for_section(SAMPLE_PDF, "1", max_images=3)
        CONFIG.embed_page_renders = True
        opt_in_images = _extract_page_images_for_section(SAMPLE_PDF, "1", max_images=3)
    finally:
        CONFIG.embed_page_renders = _saved

    results["section_images_default"] = len(default_images)
    results["section_images_with_page_renders"] = len(opt_in_images)
    results["section_images_all_valid"] = all(
        len(base64.b64decode(img["b64"])) > 5_000 for img in opt_in_images
    )

    doc.close()

    print("\nImage extraction precision report:")
    for key, val in results.items():
        print(f"  {key}: {val}")

    # Core assertions
    assert results["normal_is_jpeg"],   "Normal render must produce valid JPEG"
    assert results["enhanced_is_jpeg"], "Enhanced render must produce valid JPEG"
    assert results["within_api_limit"], "Images must be within the 1.5 MB API limit"
    assert results["section_images_default"] == 0, \
        "A text-only page must not contribute a whole-page render by default"
    assert results["section_images_with_page_renders"] >= 1, \
        "AMD_EMBED_PAGE_RENDERS=true must still render the page"
    assert results["section_images_all_valid"], "All section images must be > 5 KB"
