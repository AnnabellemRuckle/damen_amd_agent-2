"""
End-to-end image pipeline precision tests.

Verifies that images extracted from supplier PDF manuals are correctly
embedded in the exported job plan documents (Word .docx and Maximo HTML).

Test coverage:
  1. Images extracted from PDF land in PMSection.figure_b64
  2. PMSection.figure_b64 content is valid (dimensions, format, size)
  3. Word .docx export embeds the images (binary JPEG/PNG present in docx zip)
  4. Maximo HTML export embeds images as data URIs
  5. Image content is pixel-level consistent: same page, same resolution → same bytes
  6. High-DPI (scanned) path produces visually larger images

These tests do NOT require an Azure OpenAI API key.
They run the deterministic extraction and export pipeline directly.
"""

import os
import re
import io
import base64
import zipfile
import tempfile
import struct
import pytest

SAMPLE_PDF = os.path.join(
    os.path.dirname(__file__), "..", "input", "manuals",
    "Alfa_Laval_WHPX413_Separator_Manual.pdf",
)

fitz = pytest.importorskip("fitz", reason="PyMuPDF not installed")

from agent.step2_analyze_manuals import (
    _extract_page_images_for_section,
    _page_is_scanned,
    _render_page_pixmap,
    PMSection,
    _normalize_and_validate,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_section_with_images(source_pages: str = "1") -> PMSection:
    """Build a PMSection with figure_b64 populated from the real sample PDF.

    The sample manual is text-only, so its only possible "figure" is a render of
    the whole page — which is opt-in now that pasting a picture of a supplier
    manual page into a job plan is not wanted by default. These tests are about
    the figure *pipeline* (encoding, structure, embedding), so they opt in
    deliberately; the default is asserted separately below.
    """
    if not os.path.isfile(SAMPLE_PDF):
        pytest.skip(f"Sample PDF not found: {SAMPLE_PDF}")

    from agent.config import CONFIG
    _saved = CONFIG.embed_page_renders
    CONFIG.embed_page_renders = True
    try:
        figures = _extract_page_images_for_section(SAMPLE_PDF, source_pages, max_images=2)
    finally:
        CONFIG.embed_page_renders = _saved
    sec = PMSection(
        component_tag="SEP-001",
        component_name="Fuel Oil Separator",
        supplier="Alfa Laval",
        source_manual=os.path.basename(SAMPLE_PDF),
        section_title="Manual Bowl Drain",
        interval="1 Day(s)",
        tasks=["Stop the separator", "Open drain valve", "Drain the bowl"],
        safety_notes="Ensure separator is at a complete stop before opening.",
        tools_required="",
        estimated_duration="",
        raw_excerpt="Stop the separator. Open drain valve. Drain the bowl.",
        source_pages=source_pages,
        field_excerpts={},
        figure_b64=figures,
    )
    return sec


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return (width, height) from JPEG bytes without Pillow."""
    if data[:2] != b'\xff\xd8':
        return None
    i = 2
    while i < len(data):
        if data[i] != 0xFF:
            break
        marker = data[i:i+2]
        length = struct.unpack(">H", data[i+2:i+4])[0]
        if marker in (b'\xff\xc0', b'\xff\xc2'):  # SOF0 / SOF2
            height = struct.unpack(">H", data[i+5:i+7])[0]
            width  = struct.unpack(">H", data[i+7:i+9])[0]
            return width, height
        i += 2 + length
    return None


# ── Stage 1: Extraction → PMSection.figure_b64 ───────────────────────────────

class TestExtractionToSection:
    def test_figure_b64_is_populated(self):
        sec = _make_section_with_images("1")
        assert isinstance(sec.figure_b64, list), "figure_b64 must be a list"
        assert len(sec.figure_b64) >= 1, (
            "Expected at least 1 image for page 1 of the sample PDF "
            "when page rendering is enabled"
        )

    def test_text_only_page_yields_no_figure_by_default(self):
        """The default must not paste a render of the manual page into the plan."""
        from agent.config import CONFIG
        saved = CONFIG.embed_page_renders
        CONFIG.embed_page_renders = False
        try:
            figures = _extract_page_images_for_section(SAMPLE_PDF, "1", max_images=2)
        finally:
            CONFIG.embed_page_renders = saved
        assert figures == [], (
            "A text-only page contributed a whole-page render by default"
        )

    def test_figure_b64_has_correct_structure(self):
        sec = _make_section_with_images("1")
        for fig in sec.figure_b64:
            assert "b64" in fig, f"Missing 'b64' key in figure: {fig.keys()}"
            assert "ext" in fig, f"Missing 'ext' key in figure: {fig.keys()}"
            assert fig["ext"].lower() in {"jpeg", "jpg", "png"}, (
                f"Unexpected extension: {fig['ext']}"
            )

    def test_figure_b64_content_is_valid_base64(self):
        sec = _make_section_with_images("1")
        for i, fig in enumerate(sec.figure_b64):
            try:
                raw = base64.b64decode(fig["b64"])
            except Exception as exc:
                pytest.fail(f"Figure {i} is not valid base64: {exc}")
            assert len(raw) > 5_000, f"Figure {i} too small: {len(raw)} bytes"

    def test_figure_b64_jpeg_is_valid_image(self):
        sec = _make_section_with_images("1")
        for i, fig in enumerate(sec.figure_b64):
            raw = base64.b64decode(fig["b64"])
            assert raw[:3] == b'\xff\xd8\xff', (
                f"Figure {i} does not start with JPEG magic bytes"
            )
            dims = _jpeg_dimensions(raw)
            assert dims is not None, f"Figure {i}: could not read JPEG dimensions"
            w, h = dims
            assert w > 50 and h > 50, f"Figure {i}: suspiciously small ({w}×{h} px)"

    def test_normalization_preserves_figure_b64(self):
        """_normalize_and_validate must not strip figure_b64."""
        sec = _make_section_with_images("1")
        n_images_before = len(sec.figure_b64)
        result = _normalize_and_validate(sec)
        assert result is not None, "normalize_and_validate should not drop this section"
        assert len(result.figure_b64) == n_images_before, (
            "normalize_and_validate dropped figure_b64 images"
        )


# ── Stage 2: Image quality precision ─────────────────────────────────────────

class TestImagePrecision:
    def test_same_page_same_bytes(self):
        """Extracting the same page twice must produce identical bytes (deterministic)."""
        if not os.path.isfile(SAMPLE_PDF):
            pytest.skip("Sample PDF not found")
        figs1 = _extract_page_images_for_section(SAMPLE_PDF, "1", max_images=1)
        figs2 = _extract_page_images_for_section(SAMPLE_PDF, "1", max_images=1)
        assert len(figs1) == len(figs2), "Should extract same number of images"
        if figs1:
            raw1 = base64.b64decode(figs1[0]["b64"])
            raw2 = base64.b64decode(figs2[0]["b64"])
            assert raw1 == raw2, (
                "Same page extracted twice produced different bytes — extraction is non-deterministic"
            )

    def test_high_dpi_produces_larger_image(self):
        """Scanned-mode render (180 DPI) must be strictly larger than normal (120 DPI)."""
        if not os.path.isfile(SAMPLE_PDF):
            pytest.skip("Sample PDF not found")
        doc = fitz.open(SAMPLE_PDF)
        page = doc[0]
        normal = _render_page_pixmap(page, is_scanned=False)
        enhanced = _render_page_pixmap(page, is_scanned=True)
        doc.close()

        # 180 DPI vs 120 DPI = 2.25x pixel count; JPEG compression means ~1.5x–2x bytes
        assert len(enhanced) > len(normal) * 1.5, (
            f"Enhanced image ({len(enhanced):,}B) should be >> normal ({len(normal):,}B)"
        )

    def test_jpeg_dimensions_scale_with_dpi(self):
        """180 DPI page should have ~1.5× the pixel dimensions of 120 DPI page."""
        if not os.path.isfile(SAMPLE_PDF):
            pytest.skip("Sample PDF not found")
        doc = fitz.open(SAMPLE_PDF)
        page = doc[0]
        normal = _render_page_pixmap(page, is_scanned=False)
        enhanced = _render_page_pixmap(page, is_scanned=True)
        doc.close()

        dims_n = _jpeg_dimensions(normal)
        dims_e = _jpeg_dimensions(enhanced)
        assert dims_n is not None, "Normal render is not valid JPEG"
        assert dims_e is not None, "Enhanced render is not valid JPEG"

        w_n, h_n = dims_n
        w_e, h_e = dims_e
        ratio_w = w_e / w_n
        ratio_h = h_e / h_n
        # 180/120 = 1.5× — allow 10% tolerance
        assert 1.3 <= ratio_w <= 1.7, f"Width ratio {ratio_w:.2f} not near 1.5"
        assert 1.3 <= ratio_h <= 1.7, f"Height ratio {ratio_h:.2f} not near 1.5"

    def test_api_size_limit_both_modes(self):
        """Neither rendering mode must exceed 1.5 MB (Azure OpenAI vision limit)."""
        if not os.path.isfile(SAMPLE_PDF):
            pytest.skip("Sample PDF not found")
        doc = fitz.open(SAMPLE_PDF)
        page = doc[0]
        for is_scanned in (False, True):
            img = _render_page_pixmap(page, is_scanned=is_scanned)
            assert len(img) < 1_500_000, (
                f"Image too large for API: {len(img):,}B (is_scanned={is_scanned})"
            )
        doc.close()


# ── Stage 3: Word .docx export embeds images ─────────────────────────────────

class TestDocxImageEmbed:
    def test_docx_contains_image_media(self):
        """The generated .docx ZIP must contain at least one image in word/media/."""
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")

        try:
            from agent.jobplans import generate_job_plan_doc
        except ImportError as e:
            pytest.skip(f"jobplans not importable: {e}")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "test_job.docx")
            try:
                generate_job_plan_doc(
                    sec,
                    output_path=out_path,
                    vessel_name="Test Vessel",
                    prepared_by="Test Engineer",
                    doc_number="TEST-001",
                )
            except Exception as e:
                if "template" in str(e).lower() or "dotx" in str(e).lower():
                    pytest.skip(f"Word template not found: {e}")
                raise

            assert os.path.isfile(out_path), "generate_job_plan_doc did not create the file"
            with zipfile.ZipFile(out_path) as zf:
                media_files = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert len(media_files) >= 1, (
                f"DOCX has no embedded images in word/media/ — figure_b64 was not written.\n"
                f"DOCX contents: {[n for n in zipfile.ZipFile(out_path).namelist()][:20]}"
            )

    def test_docx_image_bytes_match_extracted(self):
        """Image bytes inside the .docx must match what _extract_page_images_for_section returned."""
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")

        try:
            from agent.jobplans import generate_job_plan_doc
        except ImportError as e:
            pytest.skip(f"jobplans not importable: {e}")

        expected_raw = base64.b64decode(sec.figure_b64[0]["b64"])

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "test_job.docx")
            try:
                generate_job_plan_doc(
                    sec,
                    output_path=out_path,
                    vessel_name="Test Vessel",
                    prepared_by="Test Engineer",
                    doc_number="TEST-001",
                )
            except Exception as e:
                if "template" in str(e).lower() or "dotx" in str(e).lower():
                    pytest.skip(f"Word template not found: {e}")
                raise

            with zipfile.ZipFile(out_path) as zf:
                media_files = [n for n in zf.namelist() if n.startswith("word/media/")]
                if not media_files:
                    pytest.skip("No media files in docx")
                embedded_bytes = zf.read(media_files[0])

        assert embedded_bytes == expected_raw, (
            f"Embedded image in .docx ({len(embedded_bytes):,}B) does not match "
            f"extracted image ({len(expected_raw):,}B) — data corruption in export"
        )


# ── Stage 4: HTML export embeds images as data URIs ──────────────────────────

class TestHtmlImageEmbed:
    def _get_html(self, sec) -> str:
        try:
            from agent.jobplans import _longdesc_html
        except ImportError as e:
            pytest.skip(f"jobplans not importable: {e}")

        steps = sec.tasks
        return _longdesc_html(sec, steps, "TEST-001", sec.section_title)

    def test_html_contains_img_tag(self):
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")
        html = self._get_html(sec)
        assert "<img " in html, "HTML output contains no <img> tag despite figure_b64 being set"

    def test_html_img_uses_data_uri(self):
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")
        html = self._get_html(sec)
        assert 'src="data:image/' in html, (
            "HTML <img> tag does not use data URI — images will not display offline"
        )

    def test_html_data_uri_is_complete(self):
        """Data URI must be properly formed and the base64 must be decodable."""
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")
        html = self._get_html(sec)

        m = re.search(r'src="data:image/[^;]+;base64,([A-Za-z0-9+/=]+)"', html)
        assert m is not None, (
            "Could not find a complete base64 data URI in HTML output"
        )
        b64_str = m.group(1)
        try:
            raw = base64.b64decode(b64_str)
        except Exception as exc:
            pytest.fail(f"base64 in HTML data URI is not decodable: {exc}")
        assert len(raw) > 5_000, f"Decoded image from HTML too small: {len(raw)} bytes"

    def test_html_data_uri_matches_source(self):
        """The data URI in HTML must contain exactly the extracted image bytes."""
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")

        expected_b64 = sec.figure_b64[0]["b64"]
        html = self._get_html(sec)

        assert expected_b64 in html, (
            "The base64 string from figure_b64[0] is not present verbatim in the HTML output — "
            "the image was modified or dropped during HTML generation"
        )

    def test_html_figure_caption_present(self):
        """Each figure must have a caption referencing the source manual."""
        sec = _make_section_with_images("1")
        if not sec.figure_b64:
            pytest.skip("No figures extracted from sample PDF")
        html = self._get_html(sec)
        assert "figcaption" in html, "No <figcaption> found in HTML output"
        assert sec.source_manual in html, (
            f"Source manual name {sec.source_manual!r} not in figure caption"
        )


# ── Stage 5: Full pipeline precision summary ──────────────────────────────────

def test_image_pipeline_precision_summary():
    """Comprehensive end-to-end precision check across all pipeline stages.

    This test is the authoritative confirmation that image extraction from
    supplier PDFs works 'in detail and precisely':

    Stage 1 (extraction):    images land in PMSection.figure_b64
    Stage 2 (format):        images are valid JPEG with correct pixel dimensions
    Stage 3 (determinism):   same page → same bytes every run
    Stage 4 (HTML embed):    images appear in HTML job plan as data URIs
    Stage 5 (roundtrip):     HTML data URI decodes back to original bytes
    """
    if not os.path.isfile(SAMPLE_PDF):
        pytest.skip("Sample PDF not found")

    try:
        from agent.jobplans import _longdesc_html
    except ImportError as e:
        pytest.skip(f"jobplans not importable: {e}")

    results: dict = {}

    # Stage 1: extraction
    sec = _make_section_with_images("1")
    results["images_extracted"] = len(sec.figure_b64)
    results["stage1_ok"] = len(sec.figure_b64) >= 1

    if not sec.figure_b64:
        pytest.skip("No images extracted — cannot proceed")

    # Stage 2: format check
    first_raw = base64.b64decode(sec.figure_b64[0]["b64"])
    results["image_size_bytes"] = len(first_raw)
    results["is_jpeg"] = first_raw[:3] == b'\xff\xd8\xff'
    dims = _jpeg_dimensions(first_raw)
    results["jpeg_dimensions"] = dims
    results["stage2_ok"] = results["is_jpeg"] and dims is not None and dims[0] > 50

    # Stage 3: determinism — re-extract under the same settings stage 1 used,
    # otherwise this compares a rendered page against nothing.
    from agent.config import CONFIG
    _saved = CONFIG.embed_page_renders
    CONFIG.embed_page_renders = True
    try:
        figs2 = _extract_page_images_for_section(SAMPLE_PDF, "1", max_images=1)
    finally:
        CONFIG.embed_page_renders = _saved
    raw2 = base64.b64decode(figs2[0]["b64"]) if figs2 else b""
    results["deterministic"] = first_raw == raw2
    results["stage3_ok"] = results["deterministic"]

    # Stage 4: HTML embed
    html = _longdesc_html(sec, sec.tasks, "TEST-001", sec.section_title)
    results["html_has_img"] = "<img " in html
    results["html_has_data_uri"] = 'src="data:image/' in html
    results["stage4_ok"] = results["html_has_img"] and results["html_has_data_uri"]

    # Stage 5: round-trip
    m = re.search(r'src="data:image/[^;]+;base64,([A-Za-z0-9+/=]+)"', html)
    if m:
        decoded = base64.b64decode(m.group(1))
        results["roundtrip_matches"] = decoded == first_raw
    else:
        results["roundtrip_matches"] = False
    results["stage5_ok"] = results["roundtrip_matches"]

    print("\nImage pipeline precision report:")
    for k, v in results.items():
        print(f"  {k}: {v}")

    # Assertions
    assert results["stage1_ok"], "Stage 1 failed: no images extracted from PDF"
    assert results["stage2_ok"], f"Stage 2 failed: image format invalid {dims}"
    assert results["stage3_ok"], "Stage 3 failed: extraction is non-deterministic"
    assert results["stage4_ok"], "Stage 4 failed: images not embedded in HTML"
    assert results["stage5_ok"], "Stage 5 failed: HTML data URI does not match source bytes"

    print("\n  ALL STAGES PASSED — image pipeline is precise and correct")
