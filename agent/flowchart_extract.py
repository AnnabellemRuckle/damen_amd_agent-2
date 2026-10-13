"""
agent/flowchart_extract.py
FlowExtract: vector flowchart -> linearized procedure text (Feature 4, Round 5).

PDF flowcharts are vector drawings — PyMuPDF's get_drawings() returns every
filled shape and connector line. This module:

  1. Detects pages that contain a flowchart (>= 4 filled shapes AND connecting lines).
  2. Extracts each shape's bounding rect, type (process/decision/terminal), and text.
  3. Builds a directed graph from connector lines (arrows) between shapes.
  4. Topological-sorts the graph (Kahn's BFS) to produce an ordered step list.
  5. Returns a [FLOWCHART PROCEDURE: ...] block for injection into the page text
     so the LLM has both the text scaffold AND the page image.

Only vector-embedded flowcharts are processed. Scanned/rasterised flowcharts
are already handled by the LLM-vision pass (images_b64 parameter).

Dependencies: PyMuPDF (fitz) only — already a project dependency.

Where it fits:
    Called once per PDF by agent/step2_analyze_manuals.py (via
    extract_flowcharts_from_pdf) while it is reading the manual's text. The
    returned {page_index: text} blocks are appended to those pages' text before
    the pages are scored and sent to the AI. If PyMuPDF is missing, or the
    document is longer than AMD_FLOWCHART_MAX_PAGES, it returns {} and nothing
    else changes.

Coordinates: PyMuPDF uses PDF points (1/72 inch) with y increasing DOWNWARDS,
so "higher y" means "lower on the page".
"""

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

# Minimum drawing counts to be considered a flowchart page.
_MIN_SHAPES   = 4   # filled shapes (boxes, diamonds)
_MIN_LINES    = 2   # connecting lines/arrows
# Maximum distance (PDF units, ~1pt = 1/72 inch) for endpoint-to-shape proximity.
_CONNECT_DIST = 60  # ~0.83 inches — generous to handle arrow offsets

# ── Shape helpers ────────────────────────────────────────────────────────────

def _rect_area(rect) -> float:
    """Return area of a fitz-like rect (x0,y0,x1,y1) or fitz.Rect."""
    x0, y0, x1, y1 = rect.x0, rect.y0, rect.x1, rect.y1
    return max(0.0, (x1 - x0) * (y1 - y0))


def _rect_center(rect) -> tuple[float, float]:
    """Return the (x, y) midpoint of a rect."""
    return ((rect.x0 + rect.x1) / 2.0, (rect.y0 + rect.y1) / 2.0)


def _dist(p1: tuple, p2: tuple) -> float:
    """Straight-line (Euclidean) distance between two (x, y) points."""
    return ((p1[0] - p2[0]) ** 2 + (p1[1] - p2[1]) ** 2) ** 0.5


def _classify_shape(drawing: dict) -> str:
    """Classify a filled drawing path as process / decision / terminal.

    Classification rules (heuristic):
      - Decision diamond: 4 straight-line segments, roughly equal width/height.
      - Terminal (start/end): predominately curved (oval / rounded rect).
      - Process box: default — rectangle or near-rectangle.
    """
    items = drawing.get("items", [])
    n_lines  = sum(1 for it in items if it[0] == "l")
    n_curves = sum(1 for it in items if it[0] == "c")  # cubic bezier segments
    rect = drawing.get("rect")
    if rect is None:
        return "process"
    w = max(1.0, rect.x1 - rect.x0)
    h = max(1.0, rect.y1 - rect.y0)
    aspect = w / h

    if n_curves >= 4:
        return "terminal"
    if n_lines == 4 and 0.65 < aspect < 1.55:
        # Square-ish with 4 straight sides — likely rotated diamond
        return "decision"
    return "process"


# ── Page-level analysis ───────────────────────────────────────────────────────

def _page_drawings(fitz_page, drawings=None) -> list:
    """Return a page's vector drawings, reusing an already-fetched list.

    get_drawings() is expensive on drawing-heavy pages and was previously called
    three separate times per page (detect, extract shapes, build connections).
    On a large manual that tripled an already costly full-document scan.
    """
    if drawings is not None:
        return drawings
    try:
        return fitz_page.get_drawings()
    except Exception:
        return []


def _is_flowchart_page(fitz_page, drawings=None) -> bool:
    """Return True if this page likely contains a vector flowchart.

    Criteria: at least _MIN_SHAPES filled-shape drawings AND _MIN_LINES
    separate line-only paths on the same page.  Very small shapes (< 400 sq
    pts, ~< 0.4 cm²) are excluded — they are usually decorative borders or
    tick marks, not flowchart nodes.
    """
    drawings = _page_drawings(fitz_page, drawings)
    if not drawings:
        return False

    n_shapes = 0
    n_lines  = 0
    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        area = _rect_area(rect)
        if d.get("fill") is not None and area >= 400:
            n_shapes += 1
        elif d.get("fill") is None:
            # Connector lines/arrows have very small area (thin but long).
            # Accept anything wider or taller than 8 pts in at least one dimension.
            if rect is not None and (
                (rect.x1 - rect.x0) >= 8 or (rect.y1 - rect.y0) >= 8
            ):
                n_lines += 1

    return n_shapes >= _MIN_SHAPES and n_lines >= _MIN_LINES


def _extract_shapes(fitz_page, drawings=None) -> list[dict]:
    """Return list of shape dicts for each filled drawing on the page.

    Each dict: {"rect": fitz.Rect, "type": str, "text": str, "center": (x,y)}
    """
    shapes = []
    drawings = _page_drawings(fitz_page, drawings)
    if not drawings:
        return shapes

    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        if d.get("fill") is None:
            continue
        if _rect_area(rect) < 400:
            continue
        shape_type = _classify_shape(d)
        # Get text contained inside this bounding rect.
        try:
            text = fitz_page.get_textbox(rect).strip()
        except Exception:
            text = ""
        # Skip shapes that contain no text — they are likely decorative.
        if not text:
            continue
        shapes.append({
            "rect":   rect,
            "type":   shape_type,
            "text":   re.sub(r"\s+", " ", text),
            "center": _rect_center(rect),
        })
    return shapes


def _build_connections(fitz_page, shapes: list[dict],
                       drawings=None) -> list[tuple[int, int]]:
    """Return directed edge list (src_idx, dst_idx) from connector paths.

    A connector is an unfilled path whose start point is close to one shape
    and end point is close to another shape.  Arrow direction is inferred by
    top-to-bottom y-ordering (start = higher y = upper shape; end = lower y =
    lower shape) as a fallback when endpoint proximity is ambiguous.
    """
    edges: list[tuple[int, int]] = []
    if not shapes:
        return edges
    drawings = _page_drawings(fitz_page, drawings)
    if not drawings:
        return edges

    centers = [s["center"] for s in shapes]

    def nearest(pt: tuple) -> tuple[Optional[int], float]:
        """Index of the shape whose centre is closest to `pt`, and that distance."""
        best_i, best_d = None, float("inf")
        for i, c in enumerate(centers):
            d = _dist(pt, c)
            if d < best_d:
                best_d = d
                best_i = i
        return best_i, best_d

    for d in drawings:
        if d.get("fill") is not None:
            continue  # skip filled shapes (already extracted)
        items = d.get("items", [])
        # Collect ordered waypoints of this path.
        pts: list[tuple[float, float]] = []
        for it in items:
            if it[0] == "m" and len(it) > 1:      # moveto
                p = it[1]
                pts.append((p.x, p.y))
            elif it[0] == "l" and len(it) > 1:    # lineto
                p = it[1]
                pts.append((p.x, p.y))
            elif it[0] == "c" and len(it) > 3:    # curveto — use endpoint
                p = it[3]
                pts.append((p.x, p.y))
        if len(pts) < 2:
            continue
        start_pt, end_pt = pts[0], pts[-1]
        src_i, src_d = nearest(start_pt)
        dst_i, dst_d = nearest(end_pt)
        if src_i is None or dst_i is None:
            continue
        if src_i == dst_i:
            continue  # self-loop — skip
        if src_d > _CONNECT_DIST or dst_d > _CONNECT_DIST:
            continue  # too far from any shape
        # Flip edge if it goes upward and there is no explicit arrow tip
        # (assume top-to-bottom flow).
        if shapes[src_i]["center"][1] > shapes[dst_i]["center"][1] + 10:
            src_i, dst_i = dst_i, src_i
        edges.append((src_i, dst_i))

    # Deduplicate while preserving first-seen order.
    seen: set[tuple[int, int]] = set()
    unique: list[tuple[int, int]] = []
    for e in edges:
        if e not in seen:
            seen.add(e)
            unique.append(e)
    return unique


# ── Topological sort (Kahn's BFS — no networkx needed) ───────────────────────

def _topological_sort(n: int, edges: list[tuple[int, int]]) -> list[int]:
    """Return node indices in topological order (every step after the steps
    that point to it). On a cycle only the reachable prefix is returned; the
    caller appends the remaining nodes in spatial order."""
    # in_deg[i] = number of arrows pointing INTO shape i.
    # Kahn's algorithm: repeatedly take a shape with no remaining incoming
    # arrows, output it, and remove its outgoing arrows.
    in_deg = [0] * n
    adj: list[list[int]] = [[] for _ in range(n)]
    for src, dst in edges:
        if 0 <= src < n and 0 <= dst < n:
            adj[src].append(dst)
            in_deg[dst] += 1

    queue = [i for i in range(n) if in_deg[i] == 0]
    order: list[int] = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        for nb in adj[node]:
            in_deg[nb] -= 1
            if in_deg[nb] == 0:
                queue.append(nb)

    if len(order) < n:
        # Cycle detected — fall back to top-to-bottom spatial ordering.
        logger.debug("FlowExtract: cycle detected, falling back to spatial order")
        return order  # return partial order (cycle nodes appended below)

    return order


def _spatial_order(shapes: list[dict]) -> list[int]:
    """Sort shapes top-to-bottom, left-to-right — fallback ordering."""
    return sorted(range(len(shapes)), key=lambda i: (
        round(shapes[i]["center"][1] / 20) * 20,  # bin y into 20pt rows
        shapes[i]["center"][0],
    ))


# ── Main entry point ─────────────────────────────────────────────────────────

def extract_flowchart_procedure(fitz_page) -> str:
    """Detect and linearize a flowchart on `fitz_page`.

    Returns a formatted [FLOWCHART PROCEDURE: ...] string to inject into the
    page text, or an empty string if no flowchart is detected.
    """
    # Fetch the page's vector drawings once and reuse across all three stages.
    drawings = _page_drawings(fitz_page)
    if not _is_flowchart_page(fitz_page, drawings):
        return ""

    shapes = _extract_shapes(fitz_page, drawings)
    if len(shapes) < _MIN_SHAPES:
        return ""

    edges = _build_connections(fitz_page, shapes, drawings)
    n = len(shapes)

    if edges:
        order = _topological_sort(n, edges)
        # Append any nodes not reached by topological sort (isolated or in cycle).
        reached = set(order)
        spatial_fallback = _spatial_order(shapes)
        for i in spatial_fallback:
            if i not in reached:
                order.append(i)
    else:
        # No connections detected — use spatial order.
        order = _spatial_order(shapes)

    # Build step text.
    # Detect decision branches: which nodes have >1 outgoing edge.
    out_edges: dict[int, list[int]] = {}
    for src, dst in edges:
        out_edges.setdefault(src, []).append(dst)

    lines = ["[FLOWCHART PROCEDURE (vector-extracted, also see page image):]"]
    seen_in_order = {idx: pos + 1 for pos, idx in enumerate(order)}

    for step_num, idx in enumerate(order, 1):
        s = shapes[idx]
        shape_label = {"process": "STEP", "decision": "DECISION", "terminal": "START/END"}.get(
            s["type"], "STEP"
        )
        text = s["text"][:120]  # cap per-shape text
        branch_hint = ""
        if s["type"] == "decision" and idx in out_edges and len(out_edges[idx]) >= 2:
            next_steps = [seen_in_order.get(d, "?") for d in out_edges[idx]]
            branch_hint = f" [branches to steps {', '.join(str(x) for x in next_steps)}]"
        lines.append(f"  {step_num}. ({shape_label}) {text}{branch_hint}")

    lines.append("[END FLOWCHART]")
    result = "\n".join(lines)
    logger.info("FlowExtract: linearized %d-step flowchart from page", len(order))
    return result


def extract_flowcharts_from_pdf(pdf_path: str, max_pages: int = 0) -> dict[int, str]:
    """Return a mapping of {page_index: flowchart_text} for a PDF.

    Only pages that pass the flowchart heuristic are included.
    Requires PyMuPDF (fitz).

    Args:
        pdf_path: absolute path to the PDF file.
        max_pages: scan at most this many pages (0 = use the configured limit).
            This is a whole-document vector scan that runs *before* any text is
            extracted, so on a very large manual it can dominate the run for a
            feature that only matters on a handful of pages.

    Returns:
        Dict mapping 0-based page indices to their linearized flowchart text.
        Empty dict if fitz is unavailable or no flowcharts found.
    """
    result: dict[int, str] = {}
    try:
        import fitz as _fitz  # noqa: PLC0415
    except ImportError:
        logger.debug("FlowExtract: PyMuPDF not available — skipping")
        return result

    if max_pages <= 0:
        try:
            from agent.config import CONFIG
            max_pages = CONFIG.flowchart_max_pages
        except Exception:
            max_pages = 250

    try:
        doc = _fitz.open(pdf_path)
    except Exception as exc:
        logger.warning("FlowExtract: could not open %s: %s", pdf_path, exc)
        return result

    try:
        n_pages = len(doc)
        if max_pages and n_pages > max_pages:
            logger.info(
                "FlowExtract: %d-page document exceeds the %d-page scan limit — "
                "skipping vector flowchart detection (set AMD_FLOWCHART_MAX_PAGES "
                "to change).", n_pages, max_pages,
            )
            return result
        for page_idx in range(n_pages):
            page = doc[page_idx]
            text = extract_flowchart_procedure(page)
            if text:
                result[page_idx] = text
                logger.info(
                    "FlowExtract: flowchart found on page %d of %s",
                    page_idx + 1,
                    pdf_path,
                )
    finally:
        doc.close()

    return result
