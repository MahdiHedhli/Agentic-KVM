"""OCR tool — turn a target screenshot into layout-preserving text.

The goal is to read a PiKVM screenshot of a terminal / console and return a
plain-text representation that preserves the monospaced layout: the original
column spacing and line breaks should survive, so the text reads like the
console itself rather than one concatenated blob.

Implementation
--------------
We run Tesseract with its TSV output and keep the per-character ("symbol",
level 5) boxes. Each symbol carries a pixel ``left``/``top`` and its text.
Assuming a monospaced terminal font, we estimate the cell dimensions
(character width + line height) and map every symbol back onto a grid sized
to the source resolution:

    cols = round(width_px / char_w)
    rows = round(height_px / line_h)

Blank cells stay spaces, so gaps between symbols naturally become spacing and
symbols that OCR reports on different rows land on different lines.  The
engine and cell metrics are injectable so callers can fake Tesseract in tests.

PiKVM API endpoints used:
    GET /api/streamer/snapshot  — JPEG screenshot of target display
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from statistics import median
from typing import Any

import structlog

from pikvm_mcp.tools.hid import detect_resolution_from_jpeg, screenshot_raw

logger = structlog.get_logger()


# ---------------------------------------------------------------------------
# OCR model
# ---------------------------------------------------------------------------


@dataclass
class OcrSymbol:
    """A single character (or short run) with its top-left pixel position."""

    left: int
    top: int
    width: int
    height: int
    text: str


# ---------------------------------------------------------------------------
# Tesseract engine
# ---------------------------------------------------------------------------


def tesseract_symbols(jpeg_data: bytes, *, psm: int = 6) -> list[OcrSymbol]:
    """Run Tesseract on JPEG bytes and return per-character symbol boxes.

    Uses TSV output and keeps only level-5 (symbol) entries so we get
    character-level coordinates for accurate grid reconstruction.  ``psm``
    defaults to 6 (a single uniform block of text), which suits a terminal.
    """
    import io

    from PIL import Image

    import pytesseract
    from pytesseract import Output

    image = Image.open(io.BytesIO(jpeg_data))
    data = pytesseract.image_to_data(image, output_type=Output.DICT, config=f"--psm {psm}")

    symbols: list[OcrSymbol] = []
    n = len(data.get("text", []))
    for i in range(n):
        if data["level"][i] != 5:
            continue
        text = data["text"][i]
        if not text.strip():
            continue
        symbols.append(
            OcrSymbol(
                left=int(data["left"][i]),
                top=int(data["top"][i]),
                width=int(data["width"][i]),
                height=int(data["height"][i]),
                text=text,
            )
        )
    return symbols


# ---------------------------------------------------------------------------
# Grid reconstruction
# ---------------------------------------------------------------------------


def _cluster(values: list[int], *, max_gap: int) -> list[int]:
    """Cluster sorted positions; return a representative (centroid) per cluster.

    Single-linkage on sorted values: consecutive values whose gap exceeds
    ``max_gap`` start a new cluster.  This tolerates small intra-line jitter
    in Tesseract box coordinates while separating distinct rows/columns.
    """
    if not values:
        return []
    sorted_vals = sorted(values)
    clusters: list[list[int]] = [[sorted_vals[0]]]
    for v in sorted_vals[1:]:
        if v - clusters[-1][-1] > max_gap:
            clusters.append([])
        clusters[-1].append(v)
    return [round(sum(c) / len(c)) for c in clusters]


def estimate_metrics(symbols: list[OcrSymbol]) -> tuple[float, float]:
    """Estimate monospaced cell width and line height from symbol boxes.

    Tolerates Tesseract glyph merging and per-box jitter:

    - ``char_w``: the median ratio of a symbol's pixel width to its character
      count (``width / len(text)``).  Even when Tesseract merges several
      glyphs into one box, the text length still matches the box width, so
      this ratio is a stable per-cell estimate.
    - ``line_h``: rows are recovered by clustering symbol ``top`` values
      (intra-line jitter groups together), then taking the median distance
      between consecutive row positions.

    Falls back to ``(1.0, 1.0)`` when there are no symbols.
    """
    if not symbols:
        return 1.0, 1.0

    widths = [s.width / max(1, len(s.text)) for s in symbols]
    char_w = median(widths)

    # Row clustering: intra-line jitter (a few px) must stay in one cluster
    # while real line-to-line gaps (many px) must split clusters.  Tolerate
    # jitter up to ~35% of the median symbol height.
    med_h = median(s.height for s in symbols)
    max_gap = max(1, int(0.35 * med_h))
    rows = _cluster([s.top for s in symbols], max_gap=max_gap)
    if len(rows) >= 2:
        line_h = median(b - a for a, b in zip(rows, rows[1:]))
    else:
        line_h = med_h

    return max(1.0, float(char_w)), max(1.0, float(line_h))


def reconstruct_grid(
    symbols: list[OcrSymbol],
    *,
    width: int,
    height: int,
    char_w: float,
    line_h: float,
) -> list[list[str]]:
    """Place symbols onto a grid sized to the source resolution.

    Returns a ``rows x cols`` list of single-character strings.  ``width``
    and ``height`` are the source resolution in pixels; ``char_w``/``line_h``
    are the estimated monospaced cell size.
    """
    if width <= 0 or height <= 0:
        return []
    cols = max(1, round(width / char_w))
    rows = max(1, round(height / line_h))
    grid: list[list[str]] = [[" " for _ in range(cols)] for _ in range(rows)]

    for sym in symbols:
        row = round(sym.top / line_h)
        col = round(sym.left / char_w)
        if not (0 <= row < rows):
            continue
        for offset, ch in enumerate(sym.text):
            c = col + offset
            if 0 <= c < cols:
                grid[row][c] = ch

    return grid


# ---------------------------------------------------------------------------
# Tool entry point
# ---------------------------------------------------------------------------


async def ocr_screenshot(
    client: Any,
    *,
    engine: Callable[[bytes], list[OcrSymbol]] = tesseract_symbols,
    char_w: float | None = None,
    line_h: float | None = None,
) -> dict[str, Any]:
    """Capture a screenshot and OCR it into layout-preserving text.

    Parameters
    ----------
    client:
        The PiKVM API client.
    engine:
        Callable mapping JPEG bytes to ``OcrSymbol`` boxes.  Defaults to
        ``tesseract_symbols``; inject a fake in tests.
    char_w, line_h:
        Optional explicit monospaced cell metrics.  When omitted they are
        estimated from the detected symbols.

    Returns
    -------
    dict
        - ``text``: the reconstructed console text (one line per grid row,
          trailing whitespace trimmed).
        - ``grid_width`` / ``grid_height``: the grid dimensions in cells,
          derived from the source resolution and cell metrics.
        - ``source_resolution``: the detected pixel resolution.
        - ``lines`` / ``symbols_detected``: line and symbol counts.
    """
    jpeg_data = await screenshot_raw(client)

    width, height = 0, 0
    try:
        width, height = detect_resolution_from_jpeg(jpeg_data)
    except ValueError:
        logger.warning("ocr_resolution_unknown", error="no SOF marker in screenshot")

    symbols = engine(jpeg_data)

    if not symbols:
        return {
            "text": "",
            "lines": 0,
            "grid_width": 0,
            "grid_height": 0,
            "source_resolution": {"width": width, "height": height},
            "symbols_detected": 0,
        }

    if char_w is None or line_h is None:
        char_w, line_h = estimate_metrics(symbols)

    grid = reconstruct_grid(symbols, width=width, height=height, char_w=char_w, line_h=line_h)
    lines = ["".join(row).rstrip() for row in grid]
    text = "\n".join(lines)

    return {
        "text": text,
        "lines": len(lines),
        "grid_width": len(grid[0]) if grid else 0,
        "grid_height": len(grid),
        "source_resolution": {"width": width, "height": height},
        "symbols_detected": len(symbols),
    }