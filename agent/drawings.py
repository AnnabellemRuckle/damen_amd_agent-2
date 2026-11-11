"""
agent/drawings.py — read drawings that have no text layer (outlined-text P&IDs,
scanned drawings) and attach them to the jobs that refer to them.

Why this exists
---------------
Many manufacturers export their P&ID / arrangement drawings with every letter
converted to lines. The PDF's text layer for such a page is EMPTY, so the main
extraction (which reads text) never sees the drawing, its valve/item list or
its connection labels. The JOWA calorifier manual is an example: page 10 is
the piping & instrument diagram, drawn sideways, with zero extractable text —
so the "Examine-Clean Water Heater" job came out without Figure 1 and without
Table 2 "Description per valve/item".

What it does (per drawing page, at most MAX_PAGES per manual)
-------------------------------------------------------------
1. Finds pages that are drawings but have (almost) no text.
2. Works out the orientation: sideways vs. normal from the layout of the drawn
   letters; which way round (+90 / -90) is decided by the vision model, which
   is shown both renders and picks the upright one.
3. Vision call 1 (overview with a lettered grid): upright image, is it a
   diagram, caption, where the diagram is, where the item lists are.
4. Vision call 2 (high-resolution close-ups): the item table as TEXT — so the
   engineer can copy and translate it — plus every item number in the diagram.
5. Attaches to every job whose steps or tables use those item numbers (e.g.
   V01-V05 in the valve-settings table): the diagram, cropped and upright,
   as "Figure N", and the item table, both placed after the step that refers
   to them.

Both calls are cached in the same on-disk AI cache as the main extraction.
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import io
import json
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

try:
    import fitz  # PyMuPDF
except ImportError:  # pragma: no cover - PyMuPDF is a hard dependency in practice
    fitz = None

MIN_PATHS = 300          # a drawing page has hundreds of drawn line paths
MAX_WORDS = 40           # ... and (almost) no words in its text layer
MAX_PAGES = 3            # vision reads per manual (2 calls each, cached)
GRID = 10
COLS = "ABCDEFGHIJ"
PROMPT_VERSION = "drawings-v1"

# Words that point at a drawing, in a step or on the page before a drawing.
REF_WORDS = re.compile(
    r"p\s*&\s*i\s*d|piping|instrument(?:ation)?\s+diagram|process\s+and\s+instrument|"
    r"diagram|drawing|schematic|arrangement", re.I)
# Item numbers as used on drawings: V01, PI01, LS01, T01, XV-101 ...
TAG_RE = re.compile(r"\b[A-Z]{1,4}-?\d{1,4}[A-Z]?\b")


# ── Finding drawing pages ─────────────────────────────────────────────────────

def _word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z]{2,}", text or ""))


def _has_page_sized_image(page) -> bool:
    area = abs(page.rect)
    try:
        for info in page.get_images(full=True):
            for r in page.get_image_rects(info[0]):
                if abs(r & page.rect) > 0.5 * area:
                    return True
    except Exception:
        pass
    return False


def find_textless_drawings(doc, max_pages: int = MAX_PAGES) -> list[int]:
    """1-based numbers of drawing pages whose text the PDF cannot give us.

    Pages announced by the page before (a "Process and instrument diagram"
    heading page, as in JOWA) come first.
    """
    found = []
    for i, page in enumerate(doc):
        try:
            text = page.get_text()
            if _word_count(text) > MAX_WORDS:
                continue
            if not _has_page_sized_image(page) and len(page.get_drawings()) < MIN_PATHS:
                continue
            prev = doc[i - 1].get_text()[-600:] if i else ""
        except Exception:
            continue
        found.append((0 if REF_WORDS.search(prev) else 1, i + 1))
    return [p for _, p in sorted(found)[:max_pages]]


# ── Orientation ───────────────────────────────────────────────────────────────

def glyph_orientation(page) -> str:
    """'vertical' when the drawn letters run up/down the page, else 'horizontal'.

    Outlined text is many small paths, one or two per letter. Letters of a
    line sit next to each other along the reading direction, so counting
    close neighbours side-by-side versus above/below tells the direction.
    """
    boxes = []
    for d in page.get_drawings():
        r = d.get("rect")
        if r is not None and 0.5 < max(r.width, r.height) < 14:
            boxes.append(((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2, max(r.width, r.height)))
    boxes.sort()
    xs = [b[0] for b in boxes]
    side = stacked = 0
    for x, y, s in boxes:
        lo, hi = bisect.bisect_left(xs, x - 2.2 * s), bisect.bisect_right(xs, x + 2.2 * s)
        for x2, y2, _ in boxes[lo:hi]:
            dx, dy = abs(x2 - x), abs(y2 - y)
            if dy < 0.25 * s and 0.2 * s < dx < 1.6 * s:
                side += 1
            elif dx < 0.25 * s and 0.2 * s < dy < 1.6 * s:
                stacked += 1
    return "vertical" if stacked > 1.25 * max(side, 1) else "horizontal"


def candidate_rotations(page) -> list[int]:
    """Rotations (degrees, for Matrix.prerotate) that may make the page upright."""
    from agent.step2_analyze_manuals import _drawing_rotation
    if page.get_text().strip():
        rot = _drawing_rotation(page)       # real text: its direction is known
        if rot:
            return [rot]
    return [90, -90] if glyph_orientation(page) == "vertical" else [0]


# ── Rendering ─────────────────────────────────────────────────────────────────

def _matrix(zoom: float, rot: int):
    return fitz.Matrix(zoom, zoom).prerotate(rot)


def render(page, rot: int, clip=None, long_side: int = 1600) -> bytes:
    """PNG of `clip` (default: the whole page) turned by `rot`, `long_side` px."""
    rect = fitz.Rect(clip) if clip is not None else page.rect
    zoom = long_side / max(rect.width, rect.height, 1)
    return page.get_pixmap(matrix=_matrix(zoom, rot), clip=rect).tobytes("png")


def grid_image(page, rot: int, long_side: int = 1600) -> bytes:
    """The page render with a red A-J / 1-10 grid, so the model can say where things are."""
    from PIL import Image, ImageDraw, ImageFont
    drawing = Image.open(io.BytesIO(render(page, rot, long_side=long_side))).convert("RGB")
    w, h = drawing.size
    # Labels go in a white margin OUTSIDE the drawing, so they cannot be
    # confused with the drawing's own zone markers (1-8 / A-F on the frame).
    m = max(28, w // 40)
    img = Image.new("RGB", (w + 2 * m, h + 2 * m), "white")
    img.paste(drawing, (m, m))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=int(m * 0.7))
    except TypeError:                     # Pillow < 10.1
        font = ImageFont.load_default()
    red = (220, 0, 0)
    for k in range(GRID + 1):
        x, y = m + w * k / GRID, m + h * k / GRID
        draw.line([(x, m), (x, m + h)], fill=red, width=1)
        draw.line([(m, y), (m + w, y)], fill=red, width=1)
    for k in range(GRID):
        cx, cy = m + w * (k + 0.5) / GRID, m + h * (k + 0.5) / GRID
        for pos, label in (((cx, m / 2), COLS[k]), ((cx, m + h + m / 2), COLS[k]),
                           ((m / 2, cy), str(k + 1)), ((m + w + m / 2, cy), str(k + 1))):
            draw.text(pos, label, fill=red, font=font, anchor="mm")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


_CELL_RE = re.compile(r"^\s*([A-Ja-j])\s*(10|[1-9])\s*$")


def cells_to_rect(page, rot: int, cells, pad: float = 0.25):
    """Page rectangle of a block of grid cells {"from": "C2", "to": "H7"} on the
    upright image, padded by `pad` cells. None when the cells are unusable."""
    if not isinstance(cells, dict):
        return None
    parsed = [_CELL_RE.match(str(cells.get(k, ""))) for k in ("from", "to")]
    if not all(parsed):
        return None
    cols = sorted(COLS.index(m.group(1).upper()) for m in parsed)
    rows = sorted(int(m.group(2)) - 1 for m in parsed)
    fx0, fx1 = max(0.0, (cols[0] - pad) / GRID), min(1.0, (cols[1] + 1 + pad) / GRID)
    fy0, fy1 = max(0.0, (rows[0] - pad) / GRID), min(1.0, (rows[1] + 1 + pad) / GRID)
    m = _matrix(1, rot)
    upright = page.rect * m
    inv = ~m
    pts = [fitz.Point(upright.x0 + fx * upright.width, upright.y0 + fy * upright.height) * inv
           for fx in (fx0, fx1) for fy in (fy0, fy1)]
    rect = fitz.Rect(min(p.x for p in pts), min(p.y for p in pts),
                     max(p.x for p in pts), max(p.y for p in pts)) & page.rect
    return None if rect.is_empty else rect


def inner_frame(page, drawings=None):
    """The area inside a drawing sheet's frame (zone markers 1-8 / A-F sit
    between the outer and inner frame lines). The whole page when there is no frame."""
    w, h = page.rect.width, page.rect.height
    left, right, top, bottom = [], [], [], []
    for d in drawings if drawings is not None else page.get_drawings():
        for it in d.get("items", []):
            if it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.x - p2.x) < 1 and abs(p1.y - p2.y) > 0.6 * h:
                    (left if p1.x < w / 2 else right).append(p1.x)
                elif abs(p1.y - p2.y) < 1 and abs(p1.x - p2.x) > 0.6 * w:
                    (top if p1.y < h / 2 else bottom).append(p1.y)
            elif it[0] in ("re", "qu"):
                r = it[1] if it[0] == "re" else it[1].rect
                if r.width > 0.6 * w and r.height > 0.6 * h:
                    left.append(r.x0), right.append(r.x1), top.append(r.y0), bottom.append(r.y1)
    if not (left and right and top and bottom):
        return page.rect
    return fitz.Rect(max(left), max(top), min(right), min(bottom))


def _groups(boxes: list, gap: float) -> list[list[int]]:
    """Indices of `boxes` grouped into clusters whose members are within `gap`."""
    parent = list(range(len(boxes)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    cell = max(gap * 4, 20.0)
    buckets: dict[tuple, list[int]] = {}
    for i, r in enumerate(boxes):
        for bx in range(int((r.x0 - gap) // cell), int((r.x1 + gap) // cell) + 1):
            for by in range(int((r.y0 - gap) // cell), int((r.y1 + gap) // cell) + 1):
                for j in buckets.get((bx, by), []):
                    o = boxes[j]
                    if (r.x0 - gap <= o.x1 and o.x0 <= r.x1 + gap
                            and r.y0 - gap <= o.y1 and o.y0 <= r.y1 + gap):
                        parent[find(i)] = find(j)
                buckets.setdefault((bx, by), []).append(i)
    out: dict[int, list[int]] = {}
    for i in range(len(boxes)):
        out.setdefault(find(i), []).append(i)
    return list(out.values())


def _rect_gap(a, b) -> float:
    dx = max(0.0, max(a.x0, b.x0) - min(a.x1, b.x1))
    dy = max(0.0, max(a.y0, b.y0) - min(a.y1, b.y1))
    return max(dx, dy)


def snap_to_content(page, rect, core=None, gap: float = 20.0):
    """The clip rectangle of a clean figure of the drawing inside `rect`."""
    return figure_crop(page, rect, core, gap)[0]


def figure_crop(page, rect, core=None, gap: float = 20.0):
    """(clip, blanks): shrink `rect` to the drawing inside it, for a clean figure.

    - Only content completely inside `rect` and inside the sheet frame counts
      (no frame lines, no zone markers).
    - With `core` (the cells the model named, unpadded), a cluster of lines
      only counts when it reaches into `core`; from the biggest cluster (the
      diagram) the figure grows to clusters close by (its labels), so pieces
      of a neighbouring table or note are left out.
    - `blanks`: boxes of left-out content that still fall inside the clip;
      render_figure() paints them white.
    """
    try:
        drawings = page.get_drawings()
        frame = inner_frame(page, drawings)
        area = rect & frame
        all_boxes = [fitz.Rect(d["rect"]) for d in drawings if d.get("rect") is not None]
        all_boxes += [fitz.Rect(b[:4]) for b in page.get_text("blocks")]
    except Exception:
        return rect, []
    if area.is_empty:
        area = rect

    def inside(r):
        return area.contains(fitz.Point(r.x0, r.y0)) and area.contains(fitz.Point(r.x1, r.y1))

    boxes = [r for r in all_boxes if inside(r)]
    if core is not None and boxes:
        groups = [g for g in _groups(boxes, gap)
                  if any(core.contains(fitz.Point((boxes[i].x0 + boxes[i].x1) / 2,
                                                  (boxes[i].y0 + boxes[i].y1) / 2)) for i in g)]
        if groups:
            # The diagram is the biggest group. Grow from it: its labels sit
            # close by (and labels next to labels); a group further away is a
            # piece of a neighbouring table or note, not the diagram.
            kept = [max(groups, key=len)]
            rest = [g for g in groups if g is not kept[0]]
            grew = True
            while grew and rest:
                grew = False
                for g in list(rest):
                    if any(_rect_gap(boxes[i], boxes[j]) <= 2 * gap
                           for k in kept for j in k for i in g):
                        kept.append(g)
                        rest.remove(g)
                        grew = True
            boxes = [boxes[i] for g in kept for i in g]
    union = None
    for r in boxes:
        union = fitz.Rect(r) if union is None else union | r
    if union is None or union.is_empty:
        return rect, []
    clip = (union + (-6, -6, 6, 6)) & rect
    # Whatever else shows inside the clip (a table corner beside a long
    # label) is painted out — unless it touches the diagram itself.
    grown = [k + (-1, -1, 1, 1) for k in boxes]     # thin lines have zero-size boxes
    blanks = []
    for r in all_boxes:
        rr = r + (-0.5, -0.5, 0.5, 0.5)
        if rr.intersects(clip) and not any(rr.intersects(k) for k in grown):
            blanks.append(rr & clip)
    return clip, blanks


def render_figure(page, rot: int, clip, blanks=(), dpi: int = 150) -> bytes:
    """PNG of the figure: `clip` turned upright, with `blanks` painted white."""
    m = _matrix(dpi / 72, rot)
    pix = page.get_pixmap(matrix=m, clip=clip)
    for b in blanks:
        # set_rect works in the pixmap's own coordinates, which include its origin.
        r = (fitz.Rect(b) * m).irect
        r = fitz.IRect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1)
        try:
            pix.set_rect(r, (255,) * pix.n)
        except Exception:
            pass
    return pix.tobytes("png")


# ── Vision calls ──────────────────────────────────────────────────────────────

LOCATE_SYSTEM = """You look at one drawing page from an equipment manual, for a ship maintenance engineer.
A red grid divides each image into columns A-J (left to right) and rows 1-10 (top to bottom); its red labels are in the white margin around the drawing.
Use ONLY those red margin labels for positions - ignore the drawing's own zone markers printed on its frame.

Answer with ONE JSON object:
{"upright": "A" or "B" - the image whose lettering reads normally, left to right ("A" when there is only one image),
 "is_diagram": true when the page shows a piping, instrument, process, hydraulic, pneumatic, electrical or general-arrangement diagram of the equipment,
 "caption": a short caption for the diagram, e.g. "Instrument diagram",
 "diagram_cells": {"from": "C2", "to": "H7"} - the smallest block of cells, on the upright image, holding the diagram itself: the equipment, pipes, valves, instruments and the labels on them. Leave out the frame, title block, revision block, notes and every table or list,
 "list_cells": [{"from": "A8", "to": "D10"}] - on the upright image, each table or list naming the numbered items of the diagram (valve/item list, parts list, legend). Leave out the title block and the revision block. [] when there is none.}"""

READ_SYSTEM = """You copy information from a technical drawing into a ship maintenance job plan.
Job plans are translated into other languages, so copy the text exactly.
You get close-ups of the drawing: first the diagram, then each item list drawn next to it (if any).

Answer with ONE JSON object:
{"tags": [every item number shown in the diagram, e.g. "V01", "PI01", "LS01"],
 "headers": [...],
 "rows": [[...], ...]}

Table rules:
- One row per numbered item (valve, instrument, gauge, switch, sensor), in the order of the item list (or of the numbers when there is no list).
- Piping / valve diagrams: headers exactly ["Valve/item no.", "Description", "Thread", "DN"].
  * Description: the name of the pipe connection the item sits on, as labelled in the diagram (e.g. "Drain", "Cold water inlet", "Hot water to consumers"), when the item is on such a labelled connection; otherwise the item's description from the list (e.g. "2-Way ball valve", "Level switch").
  * Thread: "Female" or "Male" when the connection label states the thread, otherwise "-".
  * DN: the nominal size from the list, "-" when not given.
- Other diagrams: headers ["Item no.", "Description"] plus any further columns the list has.
- Sentence case for descriptions (first letter capital); keep numbers, units and ranges exactly, e.g. "Temperature gauge 0-120°C".
- No rows for equipment without an item number (e.g. the tank itself) or for title-block content.
- No numbered items: "rows": []."""


def _parse_json(raw: str) -> dict:
    cleaned = re.sub(r"```(?:json)?", "", raw or "").strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        try:
            data = json.loads(cleaned[start:end + 1]) if 0 <= start < end else {}
        except json.JSONDecodeError:
            data = {}
    return data if isinstance(data, dict) else {}


def _vision_json(client, deployment: str, system: str, parts: list,
                 cache_key: Optional[str]) -> dict:
    """One JSON-mode vision call, cached. `parts` are text strings and PNG bytes."""
    from agent.step2_analyze_manuals import USAGE, _cache_get, _cache_put, _create_completion
    raw = _cache_get(cache_key) if cache_key else None
    if raw is None:
        USAGE.check_budget()
        content = []
        for p in parts:
            if isinstance(p, (bytes, bytearray)):
                b64 = base64.b64encode(p).decode()
                content.append({"type": "image_url", "image_url": {
                    "url": f"data:image/png;base64,{b64}", "detail": "high"}})
            else:
                content.append({"type": "text", "text": str(p)})
        resp = _create_completion(
            client, deployment,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": content}],
            max_completion_tokens=4000,
            response_format={"type": "json_object"})
        u = resp.usage
        USAGE.add(u.prompt_tokens, u.completion_tokens, u.total_tokens)
        raw = resp.choices[0].message.content or ""
        if cache_key:
            _cache_put(cache_key, raw)
    return _parse_json(raw)


def _key(file_hash: str, deployment: str, *parts) -> Optional[str]:
    if not file_hash:
        return None
    from agent.step2_analyze_manuals import _cache_key
    h = hashlib.sha256("|".join([PROMPT_VERSION, *map(str, parts)]).encode()).hexdigest()[:12]
    return _cache_key(file_hash, deployment, h)


def _clean_rows(headers, rows) -> tuple[list[str], list[list[str]]]:
    headers = [str(h).strip() for h in (headers or []) if h is not None]
    out = [[("" if c is None else str(c).strip()) for c in r]
           for r in (rows or []) if isinstance(r, list) and any(str(c or "").strip() for c in r)]
    width = max([len(headers)] + [len(r) for r in out]) if out else len(headers)
    return (headers + [""] * width)[:width], [(r + [""] * width)[:width] for r in out]


def read_drawing(doc, page_number: int, client, deployment: str,
                 file_hash: str = "") -> Optional[dict]:
    """Read one drawing page. Returns
    {"page", "caption", "figure": {"b64","ext","page"}, "table": {...} | None, "tags": [...]}
    or None when the page is not a diagram."""
    page = doc[page_number - 1]
    rotations = candidate_rotations(page)

    parts: list = [f"Drawing page {page_number}."]
    for label, rot in zip("AB", rotations):
        parts += [f"Image {label}:", grid_image(page, rot)]
    loc = _vision_json(client, deployment, LOCATE_SYSTEM, parts,
                       _key(file_hash, deployment, "locate", page_number, rotations, LOCATE_SYSTEM))
    if not loc.get("is_diagram"):
        logger.info("  Drawing p.%d: not a diagram — skipped", page_number)
        return None
    rot = rotations[1] if len(rotations) > 1 and str(loc.get("upright", "A")).strip().upper() == "B" \
        else rotations[0]

    area = cells_to_rect(page, rot, loc.get("diagram_cells"))
    if area is not None:
        clip, blanks = figure_crop(page, area,
                                   core=cells_to_rect(page, rot, loc.get("diagram_cells"), pad=0))
    else:
        clip, blanks = figure_crop(page, page.rect)
    lists = [r for r in (cells_to_rect(page, rot, c, pad=0.15) for c in (loc.get("list_cells") or [])
                         if isinstance(c, dict)) if r is not None][:3]

    read_parts: list = ["The diagram:", render(page, rot, clip=clip, long_side=2000)]
    for n, r in enumerate(lists, 1):
        read_parts += [f"Item list {n}:", render(page, rot, clip=r, long_side=2000)]
    data = _vision_json(client, deployment, READ_SYSTEM, read_parts,
                        _key(file_hash, deployment, "read", page_number, rot, clip, lists, READ_SYSTEM))

    headers, rows = _clean_rows(data.get("headers"), data.get("rows"))
    tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]
    tags += [r[0] for r in rows if r and r[0] and r[0] not in tags]
    table = None
    if rows:
        caption = ("Description per valve/item" if headers and headers[0].lower().startswith("valve")
                   else "Item list")
        table = {"caption": caption, "headers": headers, "rows": rows}

    figure_png = render_figure(page, rot, clip, blanks)
    caption = str(loc.get("caption") or "").strip() or "Diagram"
    logger.info("  Drawing p.%d: %s — %d item row(s), %d tag(s)",
                page_number, caption, len(rows), len(tags))
    return {"page": page_number, "caption": caption, "tags": tags, "table": table,
            "figure": {"b64": base64.b64encode(figure_png).decode(), "ext": "png",
                       "page": page_number}}


def read_textless_drawings(doc, manual_path: str, client, deployment: str) -> list[dict]:
    """Read every text-less drawing page of the manual (at most MAX_PAGES)."""
    if fitz is None or doc is None or client is None:
        return []
    from agent.step2_analyze_manuals import CostLimitExceeded, ExtractionCancelled, _file_sha256
    pages = find_textless_drawings(doc)
    if not pages:
        return []
    try:
        file_hash = _file_sha256(manual_path)
    except Exception:
        file_hash = ""
    logger.info("  Drawings without a text layer on page(s) %s — reading them with vision",
                ", ".join(map(str, pages)))
    out = []
    for p in pages:
        try:
            res = read_drawing(doc, p, client, deployment, file_hash)
        except (CostLimitExceeded, ExtractionCancelled):
            raise
        except Exception as exc:
            logger.warning("  Drawing p.%d could not be read: %s", p, exc)
            continue
        if res:
            out.append(res)
    return out


# ── Attaching to jobs ─────────────────────────────────────────────────────────

def _tag_in(tag: str, text: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(tag) + r"(?![A-Za-z0-9])", text) is not None


def _table_cells(sec) -> list[str]:
    return [c for t in (getattr(sec, "tables", []) or []) for r in t.get("rows", []) for c in r]


def section_mentions_drawing_items(sec) -> bool:
    """Cheap pre-check: is a drawing read worth paying for this job?"""
    text = " ".join(list(sec.tasks) + _table_cells(sec))
    return bool(REF_WORDS.search(text) or TAG_RE.search(text))


def _placement(sec, hits: list[str]) -> int:
    """Main step after which the drawing and its table go (0 = end of procedure)."""
    from agent.step2_analyze_manuals import main_step_indices
    for t in getattr(sec, "tables", []) or []:
        cells = [c for r in t.get("rows", []) for c in r]
        if t.get("after_step") and any(h in cells for h in hits):
            return t["after_step"]
    for n, idx in enumerate(main_step_indices(sec.tasks), 1):
        step = str(sec.tasks[idx])
        if any(_tag_in(h, step) for h in hits) or REF_WORDS.search(step):
            return n
    return 0


def _has_item_table(sec, tags: list[str]) -> bool:
    """Whether the job already has this drawing's item list (with descriptions)."""
    for t in getattr(sec, "tables", []) or []:
        if not any("description" in h.lower() for h in t.get("headers", [])):
            continue
        first = {r[0] for r in t.get("rows", []) if r}
        if tags and len(first & set(tags)) >= max(1, len(tags) // 2):
            return True
    return False


def attach_drawings(sections: list, drawings: list[dict]) -> int:
    """Attach each read drawing (figure + item table) to the jobs that use its
    item numbers. A job that only names "the P&ID" / "the diagram" gets the
    first diagram. Returns the number of jobs that received something."""
    changed = 0
    for sec in sections:
        text = " ".join(list(sec.tasks) + _table_cells(sec))
        matched = []
        for drw in drawings:
            hits = [t for t in drw["tags"] if _tag_in(t, text)]
            if hits:
                matched.append((drw, hits))
        if not matched and drawings and REF_WORDS.search(" ".join(sec.tasks)):
            matched = [(drawings[0], [])]
        for drw, hits in matched:
            after = _placement(sec, hits)
            figs = list(getattr(sec, "figure_b64", []) or [])
            same = [i for i, f in enumerate(figs)
                    if f.get("page") == drw["page"] and "caption" in f]
            if same:
                # The model already pointed at this page: keep its caption and
                # placement, but use the upright, cropped drawing instead of
                # the raw (often sideways, title-block-included) page render.
                for i in same:
                    figs[i] = dict(drw["figure"], caption=figs[i].get("caption") or drw["caption"],
                                   after_step=figs[i].get("after_step") or after)
            else:
                figs.append(dict(drw["figure"], caption=drw["caption"], after_step=after))
            sec.figure_b64 = figs
            if drw["table"] and not _has_item_table(sec, drw["tags"]):
                sec.tables = list(getattr(sec, "tables", []) or []) + [
                    dict(drw["table"], after_step=after)]
            changed += 1
    return changed
