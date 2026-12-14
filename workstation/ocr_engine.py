"""Offline RapidOCR engine + 2-up/4-up 5MP viewport-aware laterality & ruler parser."""

from __future__ import annotations

import ctypes
import datetime
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import cv2
import mss
import numpy as np
from PIL import Image, ImageDraw

# OCR passes whose text was read from native (or upscaled) pixels rather than a downscaled monitor image
_HI_RES_PASSES = ("snip", "local", "viewport", "native")
# Sharpness rank of each pass (lower = trust more) when the same text was read more than once
_PASS_RANK = {"snip": 0, "native": 1, "local": 1, "viewport": 2, "monitor": 3}

# Tier-1 explicit mammography view tags: R-CC, L-MLO, RCC, LMLO, CC-R, MLO L, etc.
_VIEW_CODES = r"(?:CC|MLO|ML|LM|XCCL|XCCM|FB|CV|AT|TAN|SPOT|MAG|SIO|LMO)"
_RE_TAG_PREFIX = re.compile(
    rf"\b(R|RT|RIGHT|L|LT|LEFT)[\s\-_/.]*({_VIEW_CODES})\b",
    re.IGNORECASE,
)
_RE_TAG_SUFFIX = re.compile(
    rf"\b({_VIEW_CODES})[\s\-_/.]+(R|RT|RIGHT|L|LT|LEFT)\b",
    re.IGNORECASE,
)
_RE_WORD_SIDE = re.compile(r"\b(RIGHT|LEFT|RT|LT)\b\.?", re.IGNORECASE)
_RE_SINGLE_RL = re.compile(r"^([RL])$")

# Ruler / lesion measurements (e.g., 12 mm(Act), 12.4 mm (ACT), 4.5cm (ACT))
_RE_ACT_MEASUREMENT = re.compile(
    r"(?<![0-9.,:])(\d+(?:[.,]\d+)?)\s*(mm|cm)\s*"
    r"(?:[\(\[\{Il1\|]\s*Act\.?(?![A-Za-z])[\)\]\}]*|Act\.?[\)\]\}])",
    re.IGNORECASE,
)
# Loose shape for retry only. Recovered text must still pass the strict ACT parser.
_RE_POSSIBLE_ACT = re.compile(
    r"[\[({|Il1]?\s*(?:a[a-z01|]{1,2}t|[4h@]ct|ac[i1l|])\.?\s*[\])}]?", re.IGNORECASE
)
_RE_STANDALONE_ACT = re.compile(
    r"^\s*(?:[\(\[\{Il1\|]\s*Act\.?[\)\]\}]*|Act\.?[\)\]\}])\s*$",
    re.IGNORECASE,
)
_RE_MEASUREMENT = re.compile(r"(?<![0-9.,:])(\d+(?:[.,]\d+)?)\s*(mm|cm)\b", re.IGNORECASE)

# Technical DICOM overlay keywords to reject when extracting ruler measurements
_RE_TECH_KEYWORDS = re.compile(
    r"(?:"
    r"\bkvp?\b|\bmas\b|\bmgy\b|\bdan\b|\bthick(?:ness)?\b|\bcomp(?:ression)?\b|"
    r"\bforce\b|\bsid\b|\bsod\b|\bagd\b|\besd\b|\bangle\b|\bdeg\b|\bfps\b|"
    r"\bzoom\b|\bww\b|\bwl\b|\bth\s*[:=]?|\bthk\b|\btarget\b|\bfilter\b"
    r")",
    re.IGNORECASE,
)

# Study date & Patient ID patterns
_RE_DOB_CUE = re.compile(r"\b(?:dob|birth|bdate|b\.?d\.?)\b|生日|出生", re.IGNORECASE)
_RE_DATE_YMD = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_RE_DATE_COMPACT = re.compile(r"\b(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\b")
_RE_DATE_ANY_COMPACT_8 = re.compile(r"\b((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\b")
_RE_DATE_DMY_NAMED = re.compile(
    r"\b(\d{1,2})[\s\-/](Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\s\-/,]+(20\d{2})\b",
    re.IGNORECASE,
)
_RE_DATE_MDY_NAMED = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\s\-/]+(\d{1,2})[\s\-,/]+(20\d{2})\b",
    re.IGNORECASE,
)
_RE_DATE_XY_Y = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](20\d{2})\b")
_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Plain ID must start a field so qualified labels like "Study ID" cannot match.
_RE_LABELED_PID = re.compile(
    r"(?:\b(?:pid|pat(?:ient)?\s*id|mrn|chart(?:\s*no\.?)?)\b|病歷號|病例號|(?:^|[|;,])\s*id\b)"
    r"\s*[:=#]?\s*([0-9]{5,10})\b",
    re.IGNORECASE,
)
_RE_NON_PID_CUE = re.compile(
    r"\b(?:acc(?:ession)?(?:\s*no\.?)?|id|study\s*id|series|instance|uid)\b|申請單號|檢查單號",
    re.IGNORECASE,
)
_RE_NUMERIC_PID = re.compile(r"\b(\d{5,10})\b")


@dataclass
class MonitorInfo:
    index: int
    left: int
    top: int
    width: int
    height: int

    @property
    def is_5mp_portrait(self) -> bool:
        return self.height > self.width and self.height >= 2000


@dataclass
class OcrBox:
    quad: list[list[float]]
    text: str
    score: float
    cx: float
    cy: float
    source_pass: str = "monitor"


@dataclass
class MeasurementCandidate:
    value_cm: str
    raw_text: str
    unit: str
    raw_value: float
    cx: float
    cy: float
    dist_to_cursor: float
    scope: str  # "viewport" | "same_side" | "monitor"
    is_act: bool = False
    source_pass: str = "monitor"
    score: float = 1.0


@dataclass
class LateralityMatch:
    side: str | None  # "Rt" | "Lt" | None
    source: str
    confidence: int
    matched_box: OcrBox | None = None
    left_half_side: str | None = None
    right_half_side: str | None = None


@dataclass
class CaptureResult:
    side: str | None
    side_source: str
    measurements: list[MeasurementCandidate] = field(default_factory=list)
    study_date: str | None = None
    study_date_source: str = ""
    pid_candidates: list[str] = field(default_factory=list)
    all_boxes: list[OcrBox] = field(default_factory=list)
    laterality_boxes: list[OcrBox] = field(default_factory=list)
    measurement_boxes: list[OcrBox] = field(default_factory=list)
    monitor_info: MonitorInfo | None = None
    cursor_rel_x: float = 0.0
    cursor_rel_y: float = 0.0
    preview_image: Image.Image | None = None
    error: str | None = None
    ocr_mode: str = ""
    ocr_backend: str = ""
    elapsed_ms: float = 0.0
    # Screen grab time before OCR started (0 when analysing a supplied image)
    capture_ms: float = 0.0
    # None for callers predating viewport tracking. An empty list means no local PID was read.
    viewport_pid_candidates: list[str] | None = None


def set_dpi_aware() -> None:
    """Ensure screen coordinates and mss captures use physical pixels on Windows."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_monitors() -> list[MonitorInfo]:
    """Return physical monitors (1-indexed like mss)."""
    with mss.mss() as sct:
        mons = sct.monitors
        result: list[MonitorInfo] = []
        for idx, m in enumerate(mons[1:], start=1):
            result.append(
                MonitorInfo(
                    index=idx,
                    left=int(m["left"]),
                    top=int(m["top"]),
                    width=int(m["width"]),
                    height=int(m["height"]),
                )
            )
        return result


def find_monitor_for_point(mx: int, my: int, monitors: list[MonitorInfo]) -> MonitorInfo | None:
    """Return the monitor containing (mx, my), handling negative virtual coordinates."""
    for m in monitors:
        if m.left <= mx < m.left + m.width and m.top <= my < m.top + m.height:
            return m
    if not monitors:
        return None
    # Fallback to nearest monitor center
    return min(
        monitors,
        key=lambda m: math.hypot(mx - (m.left + m.width / 2.0), my - (m.top + m.height / 2.0)),
    )


def _side_from_token(token: str) -> str | None:
    t = token.strip().upper().rstrip(".")
    if t in ("R", "RT", "RIGHT"):
        return "Rt"
    if t in ("L", "LT", "LEFT"):
        return "Lt"
    return None


def _box_center(quad: list[list[float]]) -> tuple[float, float]:
    xs = [pt[0] for pt in quad]
    ys = [pt[1] for pt in quad]
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _is_edge_box(cx: float, cy: float, img_w: float, img_h: float) -> bool:
    """Check if a box lies near an outer or mid-viewport edge (2-up / 4-up corners)."""
    if img_w <= 0 or img_h <= 0:
        return False
    # Normalize inside the local 2x2 half so 4-up center borders also count as viewport edges
    hx = (cx % (img_w / 2.0)) / (img_w / 2.0) if img_w >= 400 else cx / img_w
    hy = (cy % (img_h / 2.0)) / (img_h / 2.0) if img_h >= 400 else cy / img_h
    return hx < 0.20 or hx > 0.80 or hy < 0.20 or hy > 0.80


def _classify_laterality_box(
    box: OcrBox, img_w: float, img_h: float
) -> tuple[str, int, str] | None:
    """Return (side, weight, matched_label) if box encodes R/L laterality."""
    text = box.text.strip()
    if not text:
        return None

    # Tier 1: explicit mammography view tag (R-CC, L-MLO, RCC, CC-R, etc.)
    m1 = _RE_TAG_PREFIX.search(text)
    if m1:
        side = _side_from_token(m1.group(1))
        if side:
            return side, 100, m1.group(0).strip()

    m1b = _RE_TAG_SUFFIX.search(text)
    if m1b:
        side = _side_from_token(m1b.group(2))
        if side:
            return side, 100, m1b.group(0).strip()

    # Tier 2: explicit RT/LT/RIGHT/LEFT
    m2 = _RE_WORD_SIDE.search(text)
    if m2:
        side = _side_from_token(m2.group(1))
        if side:
            return side, 60, m2.group(0).strip()

    # Tier 3: standalone single R or L near viewport edges
    m3 = _RE_SINGLE_RL.match(text.upper())
    if m3 and _is_edge_box(box.cx, box.cy, img_w, img_h):
        side = _side_from_token(m3.group(1))
        if side:
            return side, 30, m3.group(1)

    return None


def _half_x(x: float, img_w: float) -> str:
    return "L" if x < img_w / 2.0 else "R"


def _half_y(y: float, img_h: float) -> str:
    return "T" if y < img_h / 2.0 else "B"


def _infer_half_sides(
    candidates: list[tuple[OcrBox, str, int, str]],
    img_w: float,
) -> tuple[str | None, str | None]:
    """Infer dominant laterality for left half and right half of the monitor."""
    best_by_half: dict[str, tuple[int, str]] = {}
    for box, side, weight, _ in candidates:
        hx = _half_x(box.cx, img_w)
        prev = best_by_half.get(hx)
        if prev is None or weight > prev[0]:
            best_by_half[hx] = (weight, side)
    left_side = best_by_half["L"][1] if "L" in best_by_half else None
    right_side = best_by_half["R"][1] if "R" in best_by_half else None
    return left_side, right_side


def parse_laterality_from_boxes(
    boxes: list[OcrBox],
    cursor_x: float,
    cursor_y: float,
    img_w: float,
    img_h: float,
) -> LateralityMatch:
    """Resolve Rt/Lt laterality with 2-up/4-up quadrant -> half-screen -> nearest priority."""
    candidates: list[tuple[OcrBox, str, int, str]] = []
    for box in boxes:
        res = _classify_laterality_box(box, img_w, img_h)
        if res is not None:
            side, weight, label = res
            candidates.append((box, side, weight, label))

    if not candidates:
        return LateralityMatch(side=None, source="OCR無標記", confidence=0)

    left_half_side, right_half_side = _infer_half_sides(candidates, img_w)
    cur_hx = _half_x(cursor_x, img_w)
    cur_hy = _half_y(cursor_y, img_h)

    def pick_best(pool: list[tuple[OcrBox, str, int, str]], scope_tag: str) -> LateralityMatch:
        best = max(
            pool,
            key=lambda item: (
                item[2],
                -math.hypot(item[0].cx - cursor_x, item[0].cy - cursor_y),
            ),
        )
        box, side, weight, label = best
        return LateralityMatch(
            side=side,
            source=f"OCR({scope_tag}): {label}",
            confidence=weight,
            matched_box=box,
            left_half_side=left_half_side,
            right_half_side=right_half_side,
        )

    # 1. Same 4-up quadrant as cursor
    same_quad = [
        c for c in candidates
        if _half_x(c[0].cx, img_w) == cur_hx and _half_y(c[0].cy, img_h) == cur_hy
    ]
    if same_quad:
        return pick_best(same_quad, "視窗")

    # 2. Same horizontal half (2-up L/R or 4-up ipsilateral CC+MLO pair)
    same_hx = [c for c in candidates if _half_x(c[0].cx, img_w) == cur_hx]
    if same_hx:
        return pick_best(same_hx, "同側半區")

    # 3. Same vertical half (2-up top/bottom layout)
    same_hy = [c for c in candidates if _half_y(c[0].cy, img_h) == cur_hy]
    if same_hy:
        return pick_best(same_hy, "同上下區")

    # 4. Fallback to overall strongest/nearest OCR marker
    return pick_best(candidates, "全螢幕")


def _convert_to_cm(num_str: str, unit: str) -> str | None:
    """Convert a raw mm/cm reading into a rounded 1-decimal cm string (0.1..20.0)."""
    clean = num_str.replace(",", ".").strip()
    try:
        val = Decimal(clean)
    except InvalidOperation:
        return None
    cm_val = val / Decimal("10") if unit.lower() == "mm" else val
    if cm_val < Decimal("0.1") or cm_val > Decimal("20.0"):
        return None
    quantized = cm_val.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    formatted = format(quantized, "f").rstrip("0").rstrip(".")
    if not formatted or formatted == "0":
        return None
    return formatted


def _box_bounds(box: OcrBox) -> tuple[float, float, float, float, float]:
    xs = [pt[0] for pt in box.quad] if box.quad else [box.cx]
    ys = [pt[1] for pt in box.quad] if box.quad else [box.cy]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return x0, y0, x1, y1, max(12.0, y1 - y0)


def _boxes_overlap_or_near(b1: OcrBox, b2: OcrBox, pad: float = 14.0) -> bool:
    x0_1, y0_1, x1_1, y1_1, h1 = _box_bounds(b1)
    x0_2, y0_2, x1_2, y1_2, h2 = _box_bounds(b2)
    if (
        (x0_1 - pad) <= x1_2
        and (x1_1 + pad) >= x0_2
        and (y0_1 - pad) <= y1_2
        and (y1_1 + pad) >= y0_2
    ):
        return True
    near_dist = max(48.0, max(h1, h2) * 1.8)
    return math.hypot(b1.cx - b2.cx, b1.cy - b2.cy) <= near_dist


def _has_adjacent_act_box(
    box: OcrBox,
    act_tag_boxes: list[OcrBox],
    img_w: float = 0.0,
    img_h: float = 0.0,
    used_act_ids: set[int] | None = None,
    min_score: float = 0.65,
) -> OcrBox | None:
    """Return an immediately adjacent unused standalone (ACT) box on the same line/quadrant."""
    if not act_tag_boxes:
        return None
    _x0, _y0, x_max, _y1, box_h = _box_bounds(box)
    y_tol = max(16.0, box_h * 0.8)
    x_gap_max = max(36.0, box_h * 1.8)
    box_hx = _half_x(box.cx, img_w) if img_w > 0 else "L"
    box_hy = _half_y(box.cy, img_h) if img_h > 0 else "T"

    best: OcrBox | None = None
    best_dx = float("inf")
    for tag in act_tag_boxes:
        if tag is box or tag.source_pass != box.source_pass:
            continue
        if used_act_ids is not None and id(tag) in used_act_ids:
            continue
        if tag.score < min_score:
            continue
        if img_w > 0 and img_h > 0:
            if _half_x(tag.cx, img_w) != box_hx or _half_y(tag.cy, img_h) != box_hy:
                continue
        if abs(tag.cy - box.cy) > y_tol:
            continue
        tag_x_min, _ty0, _tx1, _ty1, _th = _box_bounds(tag)
        dx = tag_x_min - x_max
        if -12.0 <= dx <= x_gap_max and dx < best_dx:
            best_dx = dx
            best = tag
    return best


def _is_scale_bar_measurement(
    box: OcrBox,
    raw_val: float,
    unit: str,
    img_w: float,
    img_h: float,
    screen_boxes: list[OcrBox],
) -> bool:
    """SecurView changes the scale value with zoom but keeps the label at the footer."""
    if box.source_pass == "snip" or img_w < 400.0 or img_h < 400.0:
        return False

    rx, ry = box.cx / img_w, box.cy / img_h
    # Across the very bottom, or higher up at a column centre / edge.
    # Do not extend the full 12% exclusion band to arbitrary lesion lengths.
    column_x = (rx * 2) % 1.0
    aligned = min(column_x, 1 - column_x, abs(column_x - 0.5)) <= 0.16
    if ry >= 0.95 or (ry >= 0.88 and aligned):
        return True

    # Keep the older 10 mm border rule for side scales and incomplete headers.
    mm_val = raw_val if unit.lower() == "mm" else raw_val * 10.0
    if abs(mm_val - 10.0) < 0.05:
        return (ry >= 0.88 or rx <= 0.05 or rx >= 0.95
                or (0.46 <= ry < 0.5)
                or (0.44 <= ry < 0.5 and (column_x <= 0.16 or column_x >= 0.84)))

    # In 2-up the centre of the screen is inside the image. Only infer an
    # upper footer when the lower row has its own view header.
    if 0.44 <= ry < 0.5 and (aligned or ry >= 0.48):
        return any(
            0.5 <= b.cy / img_h < 0.62 and b.score >= 0.65
            and (_RE_TAG_PREFIX.search(b.text) or _RE_TAG_SUFFIX.search(b.text))
            for b in screen_boxes
        )
    return False


def _extract_valid_measurement_cm(
    box: OcrBox,
    match: re.Match[str],
    img_w: float,
    img_h: float,
    screen_boxes: list[OcrBox] | None,
) -> tuple[str, float, str] | None:
    """Convert a regex match to (formatted_cm, raw_val, unit) unless excluded as a scale bar."""
    num_str = match.group(1).replace(",", ".")
    unit = match.group(2).lower()
    try:
        raw_val = float(num_str)
    except ValueError:
        return None
    if screen_boxes is not None and _is_scale_bar_measurement(box, raw_val, unit, img_w, img_h, screen_boxes):
        return None
    formatted_cm = _convert_to_cm(num_str, unit)
    if not formatted_cm:
        return None
    return formatted_cm, raw_val, unit


def _box_has_clinical_act_measurement(
    box: OcrBox,
    act_tag_boxes: list[OcrBox],
    screen_boxes: list[OcrBox],
    img_w: float,
    img_h: float,
) -> bool:
    """Return True if box contains at least one clinical (ACT) measurement outside scale-bar zones."""
    text = box.text.strip()
    act_spans: list[tuple[int, int]] = []
    for m in _RE_ACT_MEASUREMENT.finditer(text):
        act_spans.append((m.start(), m.end()))
        if _extract_valid_measurement_cm(box, m, img_w, img_h, screen_boxes) is not None:
            return True

    if _has_adjacent_act_box(box, act_tag_boxes, img_w=img_w, img_h=img_h) is None:
        return False

    for m in _RE_MEASUREMENT.finditer(text):
        if any(not (m.end() <= s or m.start() >= e) for s, e in act_spans):
            continue
        if _extract_valid_measurement_cm(box, m, img_w, img_h, screen_boxes) is not None:
            return True
    return False


def parse_measurements_from_boxes(
    boxes: list[OcrBox],
    cursor_x: float,
    cursor_y: float,
    img_w: float,
    img_h: float,
    left_half_side: str | None = None,
    right_half_side: str | None = None,
    active_side: str | None = None,
    require_act: bool = True,
) -> list[MeasurementCandidate]:
    """Extract clinical ruler measurements in cm, scoped for 2-up/4-up viewports."""
    cur_hx = _half_x(cursor_x, img_w) if img_w > 0 else "L"
    cur_hy = _half_y(cursor_y, img_h) if img_h > 0 else "T"

    # Determine if contralateral half clearly belongs to the opposite breast
    split_breasts = (
        left_half_side in ("Rt", "Lt")
        and right_half_side in ("Rt", "Lt")
        and left_half_side != right_half_side
    )

    act_tag_boxes = [
        b for b in boxes if b.score >= 0.65 and _RE_STANDALONE_ACT.match(b.text or "")
    ]
    hi_res_boxes = [b for b in boxes if b.source_pass in _HI_RES_PASSES]
    used_act_ids: set[int] = set()

    raw_candidates: list[MeasurementCandidate] = []
    for box in boxes:
        if box.score < 0.65:
            continue
        text = box.text.strip()
        if not text:
            continue
        if _RE_TECH_KEYWORDS.search(text):
            continue

        # Suppress blurry downscaled monitor-pass ghost readings wherever higher-res passes scanned
        if box.source_pass == "monitor" and any(
            _boxes_overlap_or_near(box, hb) for hb in hi_res_boxes
        ):
            continue

        # Scope check in 2-up / 4-up layout
        box_hx = _half_x(box.cx, img_w) if img_w > 0 else cur_hx
        box_hy = _half_y(box.cy, img_h) if img_h > 0 else cur_hy

        if split_breasts and box_hx != cur_hx:
            # Opposite breast viewport — exclude so contralateral rulers do not pollute chips
            continue

        if box_hx == cur_hx and box_hy == cur_hy:
            scope = "viewport"
        elif box_hx == cur_hx:
            scope = "same_side"
        else:
            # If user forced or active_side matches split half, check
            if active_side and ((box_hx == "L" and left_half_side and left_half_side != active_side) or
                                (box_hx == "R" and right_half_side and right_half_side != active_side)):
                continue
            scope = "monitor"

        act_spans: list[tuple[int, int]] = []
        for m in _RE_ACT_MEASUREMENT.finditer(text):
            act_spans.append((m.start(), m.end()))
            parsed = _extract_valid_measurement_cm(
                box, m, img_w, img_h, boxes if require_act else None
            )
            if parsed is None:
                continue
            formatted_cm, raw_val, unit = parsed

            dist = math.hypot(box.cx - cursor_x, box.cy - cursor_y)
            raw_candidates.append(
                MeasurementCandidate(
                    value_cm=formatted_cm,
                    raw_text=m.group(0).strip(),
                    unit=unit,
                    raw_value=raw_val,
                    cx=box.cx,
                    cy=box.cy,
                    dist_to_cursor=dist,
                    scope=scope,
                    is_act=True,
                    source_pass=box.source_pass,
                    score=box.score,
                )
            )

        adj_act = _has_adjacent_act_box(
            box, act_tag_boxes, img_w=img_w, img_h=img_h, used_act_ids=used_act_ids
        )
        if adj_act is None and require_act:
            continue

        for m in _RE_MEASUREMENT.finditer(text):
            if any(not (m.end() <= s or m.start() >= e) for s, e in act_spans):
                continue
            parsed = _extract_valid_measurement_cm(
                box, m, img_w, img_h, boxes if require_act else None
            )
            if parsed is None:
                continue
            formatted_cm, raw_val, unit = parsed

            dist = math.hypot(box.cx - cursor_x, box.cy - cursor_y)
            is_paired_act = adj_act is not None
            if adj_act is not None:
                used_act_ids.add(id(adj_act))
            raw_txt = f"{m.group(0)} {adj_act.text.strip()}" if adj_act is not None else m.group(0)
            raw_candidates.append(
                MeasurementCandidate(
                    value_cm=formatted_cm,
                    raw_text=raw_txt,
                    unit=unit,
                    raw_value=raw_val,
                    cx=box.cx,
                    cy=box.cy,
                    dist_to_cursor=dist,
                    scope=scope,
                    is_act=is_paired_act,
                    source_pass=box.source_pass,
                    score=box.score,
                )
            )

    # SecurView noise elimination: if (Act) measurements exist, discard bare mm/cm (e.g. compression thickness)
    if any(c.is_act for c in raw_candidates):
        raw_candidates = [c for c in raw_candidates if c.is_act]

    scope_rank = {"viewport": 0, "same_side": 1, "monitor": 2}
    pass_rank = _PASS_RANK

    # First keep only the sharpest pass's reading per physical location on screen
    raw_candidates.sort(
        key=lambda c: (
            pass_rank.get(c.source_pass, 4),
            scope_rank.get(c.scope, 3),
            c.dist_to_cursor,
            -c.score,
        )
    )

    def same_location(a: MeasurementCandidate, b: MeasurementCandidate) -> bool:
        distance = math.hypot(a.cx - b.cx, a.cy - b.cy)
        # The wide legacy tolerance would merge adjacent native and retry lines.
        if a.source_pass == b.source_pass or {a.source_pass, b.source_pass} == {"native", "local"}:
            return distance < 22.0
        return distance < 55.0

    spatial_unique: list[MeasurementCandidate] = []
    for cand in raw_candidates:
        if any(same_location(cand, k) for k in spatial_unique):
            continue
        spatial_unique.append(cand)

    spatial_unique.sort(key=lambda c: (scope_rank.get(c.scope, 3), c.dist_to_cursor))

    # Deduplicate overlapping readings within 0.05 cm (keeping best scope / closest)
    deduped: list[MeasurementCandidate] = []
    for cand in spatial_unique:
        cand_f = float(cand.value_cm)
        if any(abs(cand_f - float(existing.value_cm)) < 0.05 for existing in deduped):
            continue
        deduped.append(cand)

    return deduped


def _safe_date(year: int, month: int, day: int) -> datetime.date | None:
    if not (2010 <= year <= 2035):
        return None
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


def parse_study_date_from_boxes(
    boxes: list[OcrBox],
    cursor_x: float,
    cursor_y: float,
    img_w: float,
    img_h: float,
) -> tuple[str | None, str]:
    """Extract the most likely current Study Date (YYYY-MM-DD), excluding DOB."""
    cur_hx = _half_x(cursor_x, img_w) if img_w > 0 else "L"
    cur_hy = _half_y(cursor_y, img_h) if img_h > 0 else "T"

    # (in_quadrant, in_half, priority, date_obj, raw_text)
    candidates: list[tuple[bool, bool, int, datetime.date, str]] = []

    for box in boxes:
        text = box.text.strip()
        if not text or _RE_DOB_CUE.search(text):
            continue

        in_hx = (_half_x(box.cx, img_w) == cur_hx) if img_w > 0 else True
        in_quad = (in_hx and _half_y(box.cy, img_h) == cur_hy) if img_h > 0 else True

        for m in _RE_DATE_YMD.finditer(text):
            d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if d:
                candidates.append((in_quad, in_hx, 3, d, m.group(0)))

        for m in _RE_DATE_DMY_NAMED.finditer(text):
            mon = _MONTH_MAP.get(m.group(2)[:3].lower(), 0)
            d = _safe_date(int(m.group(3)), mon, int(m.group(1)))
            if d:
                candidates.append((in_quad, in_hx, 3, d, m.group(0)))

        for m in _RE_DATE_MDY_NAMED.finditer(text):
            mon = _MONTH_MAP.get(m.group(1)[:3].lower(), 0)
            d = _safe_date(int(m.group(3)), mon, int(m.group(2)))
            if d:
                candidates.append((in_quad, in_hx, 3, d, m.group(0)))

        for m in _RE_DATE_COMPACT.finditer(text):
            d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if d:
                candidates.append((in_quad, in_hx, 2, d, m.group(0)))

        for m in _RE_DATE_XY_Y.finditer(text):
            a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            d = None
            if a > 12:
                d = _safe_date(y, b, a)
            elif b > 12:
                d = _safe_date(y, a, b)
            else:
                d = _safe_date(y, b, a) or _safe_date(y, a, b)
            if d:
                candidates.append((in_quad, in_hx, 1, d, m.group(0)))

    if not candidates:
        return None, ""

    # Prefer dates in the cursor's viewport quadrant; within scope, pick newest study date
    quad_cands = [c for c in candidates if c[0]]
    pool = quad_cands if quad_cands else candidates
    best = max(pool, key=lambda c: (c[3], c[2], 1 if c[1] else 0))
    return best[3].isoformat(), f"OCR: {best[4]}"


def _reading_order_key(box: OcrBox, line_tol: float = 12.0) -> tuple[int, float]:
    """Top-to-bottom, then left-to-right; boxes within line_tol px vertically share a line."""
    return int(box.cy // line_tol), box.cx


def parse_pid_candidates_from_boxes(
    boxes: list[OcrBox],
    cursor_x: float | None = None,
    cursor_y: float | None = None,
    img_w: float = 0.0,
    img_h: float = 0.0,
    *,
    labeled_only: bool = False,
) -> list[str]:
    """Extract likely patient chart IDs from DICOM overlay text.

    Labeled IDs come before bare numbers. When the cursor position is given, boxes are
    ranked cursor viewport -> same half -> rest; within each scope sharper OCR passes come
    before the downscaled monitor pass (so a blurred duplicate reading of the same ID cannot
    win), then reading order. Callers must restrict the input to the cursor viewport
    when choosing an ID for automatic entry.
    """
    if cursor_x is not None and cursor_y is not None and img_w > 0 and img_h > 0:
        cur_hx = _half_x(cursor_x, img_w)
        cur_hy = _half_y(cursor_y, img_h)

        def scope_rank(b: OcrBox) -> int:
            if _half_x(b.cx, img_w) != cur_hx:
                return 2
            return 0 if _half_y(b.cy, img_h) == cur_hy else 1

        boxes = sorted(
            boxes,
            key=lambda b: (scope_rank(b), _PASS_RANK.get(b.source_pass, 4), *_reading_order_key(b)),
        )

    labeled: list[str] = []
    unlabeled: list[str] = []
    seen: set[str] = set()

    for box in boxes:
        text = box.text.strip()
        if not text:
            continue

        # Collect 8-digit YYYYMMDD dates present in this box so we don't mistake dates for PIDs
        compact_dates = {m.group(0) for m in _RE_DATE_ANY_COMPACT_8.finditer(text)}

        for m in _RE_LABELED_PID.finditer(text):
            val = m.group(1)
            if val not in seen:
                seen.add(val)
                labeled.append(val)

        if labeled_only or _RE_DOB_CUE.search(text) or _RE_NON_PID_CUE.search(text):
            continue

        for m in _RE_NUMERIC_PID.finditer(text):
            val = m.group(1)
            if val in compact_dates or val in seen:
                continue
            seen.add(val)
            unlabeled.append(val)

    return labeled + unlabeled


def resolve_zone_fallback(
    monitor: MonitorInfo,
    cursor_rel_x: float,
    cursor_rel_y: float,
    config: dict[str, Any],
) -> tuple[str | None, str]:
    """Determine Rt/Lt fallback from user zone config or 5MP portrait default."""
    zones = config.get("monitor_zones", {}) or {}
    mode = zones.get(str(monitor.index), "auto")

    if mode == "none":
        return None, "未設定區域預設"

    if mode == "auto":
        if monitor.is_5mp_portrait:
            side = "Rt" if cursor_rel_x < monitor.width / 2.0 else "Lt"
            return side, "5MP預設(左Rt/右Lt)"
        return None, "OCR無標記"

    if mode == "full_rt":
        return "Rt", "螢幕預設 Rt"
    if mode == "full_lt":
        return "Lt", "螢幕預設 Lt"
    if mode == "split_x_rl":
        side = "Rt" if cursor_rel_x < monitor.width / 2.0 else "Lt"
        return side, "區域預設(左Rt/右Lt)"
    if mode == "split_x_lr":
        side = "Lt" if cursor_rel_x < monitor.width / 2.0 else "Rt"
        return side, "區域預設(左Lt/右Rt)"
    if mode == "split_y_rl":
        side = "Rt" if cursor_rel_y < monitor.height / 2.0 else "Lt"
        return side, "區域預設(上Rt/下Lt)"
    if mode == "split_y_lr":
        side = "Lt" if cursor_rel_y < monitor.height / 2.0 else "Rt"
        return side, "區域預設(上Lt/下Rt)"

    return None, "OCR無標記"


OCR_BACKEND_OPENVINO = "openvino"
OCR_BACKEND_ONNXRUNTIME = "onnxruntime"


class _OpenVinoSession:
    """Drop-in for RapidOCR's OrtInferSession that runs the same ONNX file on OpenVINO CPU.

    On Intel CPUs OpenVINO runs the PP-OCR det model ~3-4x and the rec model ~1.5x faster
    than ONNX Runtime with numerically identical output. Everything except inference
    (character list lookup, etc.) is delegated to the original ORT session object.

    Precision is pinned to f32: on CPUs with AVX-512 BF16 / AMX (Xeon, Zen 4/5) OpenVINO
    otherwise defaults to bf16, which shifts the rec output by ~0.03 so the ORT match check
    rejected the swap and the engine silently fell back to the ~3x slower ORT path.
    """

    def __init__(self, core: Any, ort_session: Any) -> None:
        model_path = getattr(getattr(ort_session, "session", None), "_model_path", None)
        if not model_path:
            raise RuntimeError("ONNX model path unavailable")
        self._ort = ort_session
        compiled = core.compile_model(
            str(model_path),
            "CPU",
            {"PERFORMANCE_HINT": "LATENCY", "INFERENCE_PRECISION_HINT": "f32"},
        )
        self._request = compiled.create_infer_request()

    def __call__(self, input_content: np.ndarray) -> list[np.ndarray]:
        return [self._request.infer({0: input_content})[0]]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ort, name)


class OcrEngine:
    """Thread-safe lazy singleton wrapper around RapidOCR (OpenVINO or ONNX Runtime inference)."""

    _instance: OcrEngine | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        from rapidocr_onnxruntime import RapidOCR

        self._ocr = RapidOCR()
        self._infer_lock = threading.Lock()
        self.backend = self._use_openvino_if_available()
        self._use_fast_det_preprocess()

    def _use_fast_det_preprocess(self) -> None:
        """Replace RapidOCR's float64 numpy det normalisation (~70 ms on 5MP) with cv2's blob.

        DetPreProcess computes (x * scale - mean) / std with float64 mean/std arrays, which
        silently promotes the whole image to float64. cv2.dnn.blobFromImage computes the same
        (x - mean / scale) * (scale / std) in float32 and emits NCHW directly.
        """
        try:
            det = self._stage(self._ocr, "text_det", "text_detector")
        except AttributeError:
            return
        orig_get = getattr(det, "get_preprocess", None)
        if orig_get is None:
            return

        class _FastDetPreProcess:
            def __init__(self, pre: Any) -> None:
                self._pre = pre
                scale = float(pre.scale)
                mean = np.asarray(pre.mean, dtype=np.float64).reshape(-1)
                std = np.asarray(pre.std, dtype=np.float64).reshape(-1)
                self._uniform = bool(np.allclose(mean, mean[0]) and np.allclose(std, std[0]))
                self._mean_px = (float(mean[0]) / scale,) * 3
                self._factor = scale / float(std[0])

            def __call__(self, img: np.ndarray) -> np.ndarray | None:
                if not self._uniform or img.ndim != 3 or img.shape[2] != 3:
                    return self._pre(img)
                resized = self._pre.resize(img)
                if resized is None:
                    return None
                return cv2.dnn.blobFromImage(
                    resized, scalefactor=self._factor, mean=self._mean_px, swapRB=False, crop=False
                )

        def get_preprocess(max_wh: int) -> Any:
            return _FastDetPreProcess(orig_get(max_wh))

        probe = np.random.default_rng(2).integers(0, 256, (96, 128, 3), dtype=np.uint8)
        try:
            ref = orig_get(128)(probe)
            if np.allclose(get_preprocess(128)(probe), ref, atol=1e-5):
                det.get_preprocess = get_preprocess
        except Exception:
            pass

    def _use_openvino_if_available(self) -> str:
        """Swap det/rec inference to OpenVINO when it is installed and matches ORT output."""
        if os.environ.get("MAMMO_OCR_BACKEND", "").strip().lower() == OCR_BACKEND_ONNXRUNTIME:
            return OCR_BACKEND_ONNXRUNTIME
        try:
            import openvino as ov
        except Exception:
            return OCR_BACKEND_ONNXRUNTIME
        try:
            core = ov.Core()
            det = self._stage(self._ocr, "text_det", "text_detector")
            rec = self._stage(self._ocr, "text_rec", "text_recognizer")
            swaps = [
                (det, "infer", np.random.default_rng(0).random((1, 3, 96, 128), np.float32)),
                (rec, "session", np.random.default_rng(1).random((2, 3, 48, 320), np.float32)),
            ]
            replacements = []
            for stage, attr, probe in swaps:
                ort_sess = getattr(stage, attr)
                ov_sess = _OpenVinoSession(core, ort_sess)
                # Refuse the swap unless OpenVINO reproduces ORT's output on this CPU
                if not np.allclose(ov_sess(probe)[0], ort_sess(probe)[0], atol=1e-3):
                    return OCR_BACKEND_ONNXRUNTIME
                replacements.append((stage, attr, ov_sess))
            for stage, attr, ov_sess in replacements:
                setattr(stage, attr, ov_sess)
            return OCR_BACKEND_OPENVINO
        except Exception:
            return OCR_BACKEND_ONNXRUNTIME

    @staticmethod
    def _stage(ocr: Any, *names: str) -> Any:
        """Return the first RapidOCR stage attribute present (names changed across releases)."""
        for name in names:
            stage = getattr(ocr, name, None)
            if stage is not None:
                return stage
        raise AttributeError(f"RapidOCR object has none of {names}")

    @classmethod
    def get_instance(cls) -> OcrEngine:
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def detect_quads(self, arr: np.ndarray) -> list[np.ndarray]:
        """Run only the text detector; return 4-point quads in `arr` pixel coordinates."""
        # rapidocr-onnxruntime >= 1.4 names it text_det; 1.3.x names it text_detector
        detector = self._stage(self._ocr, "text_det", "text_detector")
        with self._infer_lock:
            dt_boxes, _ = detector(arr)
        if dt_boxes is None:
            return []
        return [np.asarray(q, dtype=np.float32) for q in dt_boxes]

    def recognize_crops(self, crops: list[np.ndarray]) -> list[tuple[str, float]]:
        """Run only the text recognizer on pre-cropped line images."""
        if not crops:
            return []
        # rapidocr-onnxruntime >= 1.4 names it text_rec; 1.3.x names it text_recognizer
        recognizer = self._stage(self._ocr, "text_rec", "text_recognizer")
        with self._infer_lock:
            rec_res, _ = recognizer(crops)
        return [(str(item[0]), float(item[1])) for item in rec_res]

    @property
    def text_score(self) -> float:
        return float(getattr(self._ocr, "text_score", 0.5))

    def detect_image(self, image: Image.Image, source_pass: str = "monitor") -> list[OcrBox]:
        """Run RapidOCR on a PIL Image and return structured OcrBox items."""
        arr = np.asarray(image.convert("RGB"))
        with self._infer_lock:
            # Screen overlay text is never upside down: skip the 0/180 degree classifier
            result, _ = self._ocr(arr, use_cls=False)
        if not result:
            return []
        boxes: list[OcrBox] = []
        for item in result:
            quad, text, score = item[0], str(item[1]), float(item[2])
            cx, cy = _box_center(quad)
            boxes.append(
                OcrBox(
                    quad=quad,
                    text=text,
                    score=score,
                    cx=cx,
                    cy=cy,
                    source_pass=source_pass,
                )
            )
        return boxes


def _transform_boxes(
    boxes: list[OcrBox],
    scale_x: float,
    scale_y: float,
    offset_x: float,
    offset_y: float,
) -> list[OcrBox]:
    transformed: list[OcrBox] = []
    for b in boxes:
        new_quad = [[pt[0] * scale_x + offset_x, pt[1] * scale_y + offset_y] for pt in b.quad]
        cx, cy = _box_center(new_quad)
        transformed.append(
            OcrBox(
                quad=new_quad,
                text=b.text,
                score=b.score,
                cx=cx,
                cy=cy,
                source_pass=b.source_pass,
            )
        )
    return transformed


def _grab_rgb(region: dict[str, int]) -> np.ndarray:
    """Grab a screen region as a contiguous HxWx3 uint8 RGB array.

    One cv2 pass straight from mss's BGRA buffer (~1 ms on 3MP) instead of PIL frombytes plus
    np.asarray (~10 ms on 3MP, more on 5MP). The GDI grab itself is unchanged.
    """
    with mss.mss() as sct:
        shot = sct.grab(region)
        bgra = np.frombuffer(shot.raw, dtype=np.uint8).reshape(shot.height, shot.width, 4)
        return cv2.cvtColor(bgra, cv2.COLOR_BGRA2RGB)


def _grab_pil(region: dict[str, int]) -> Image.Image:
    return Image.fromarray(_grab_rgb(region))


def _image_size(img: Image.Image | np.ndarray) -> tuple[int, int]:
    """(width, height) of a PIL image or an HxWxC array."""
    if isinstance(img, np.ndarray):
        return int(img.shape[1]), int(img.shape[0])
    return img.size


def _as_pil(img: Image.Image | np.ndarray) -> Image.Image:
    return Image.fromarray(img) if isinstance(img, np.ndarray) else img


def _build_annotated_preview(
    monitor_img: Image.Image,
    all_boxes: list[OcrBox],
    lat_boxes: list[OcrBox],
    meas_boxes: list[OcrBox],
    cursor_x: float,
    cursor_y: float,
) -> Image.Image:
    """Create a monochrome-friendly scaled preview with 2x2 grid and weight-coded OCR boxes."""
    w, h = monitor_img.size
    max_preview = 760.0
    scale = min(1.0, max_preview / max(w, h))
    pw, ph = max(1, int(w * scale)), max(1, int(h * scale))
    preview = monitor_img.resize((pw, ph), Image.Resampling.BILINEAR).convert("RGB")
    draw = ImageDraw.Draw(preview)

    # 2x2 viewport grid
    draw.line([(pw // 2, 0), (pw // 2, ph)], fill=(135, 135, 140), width=2)
    draw.line([(0, ph // 2), (pw, ph // 2)], fill=(135, 135, 140), width=2)

    lat_ids = {id(b) for b in lat_boxes}
    meas_ids = {id(b) for b in meas_boxes}

    for b in all_boxes:
        pts = [(pt[0] * scale, pt[1] * scale) for pt in b.quad]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)

        if id(b) in lat_ids:
            # Thick bright white + black outer shadow + [R/L] tag
            draw.rectangle([(x0 - 1, y0 - 1), (x1 + 1, y1 + 1)], outline=(0, 0, 0), width=2)
            draw.polygon(pts, outline=(255, 255, 255), width=4)
            draw.text((x0, max(0.0, y0 - 12)), "[R/L]", fill=(255, 255, 255))
        elif id(b) in meas_ids:
            # Double-frame bright white + [ACT] tag
            draw.rectangle([(x0 - 2, y0 - 2), (x1 + 2, y1 + 2)], outline=(0, 0, 0), width=1)
            draw.rectangle([(x0, y0), (x1, y1)], outline=(240, 240, 240), width=2)
            draw.rectangle([(x0 + 3, y0 + 3), (x1 - 3, y1 - 3)], outline=(240, 240, 240), width=1)
            draw.text((x0, max(0.0, y0 - 12)), "[ACT]", fill=(240, 240, 240))
        else:
            draw.polygon(pts, outline=(130, 130, 130))

    # High-contrast black-and-white cursor crosshair
    cx_p, cy_p = int(cursor_x * scale), int(cursor_y * scale)
    r = 9
    draw.ellipse([(cx_p - r, cy_p - r), (cx_p + r, cy_p + r)], outline=(0, 0, 0), width=4)
    draw.ellipse([(cx_p - r, cy_p - r), (cx_p + r, cy_p + r)], outline=(255, 255, 255), width=2)
    draw.line([(cx_p - 15, cy_p), (cx_p + 15, cy_p)], fill=(0, 0, 0), width=4)
    draw.line([(cx_p, cy_p - 15), (cx_p, cy_p + 15)], fill=(0, 0, 0), width=4)
    draw.line([(cx_p - 14, cy_p), (cx_p + 14, cy_p)], fill=(255, 255, 255), width=2)
    draw.line([(cx_p, cy_p - 14), (cx_p, cy_p + 14)], fill=(255, 255, 255), width=2)
    return preview


OCR_MODE_DETECT_ONCE = "detect_once"
OCR_MODE_LEGACY = "legacy_2pass"


def _crop_quad(img: np.ndarray, quad: np.ndarray) -> np.ndarray | None:
    """Perspective-crop one detected text quad out of `img` (RapidOCR's crop convention)."""
    pts = quad.astype(np.float32)
    crop_w = int(max(np.linalg.norm(pts[0] - pts[1]), np.linalg.norm(pts[2] - pts[3])))
    crop_h = int(max(np.linalg.norm(pts[0] - pts[3]), np.linalg.norm(pts[1] - pts[2])))
    if crop_w < 2 or crop_h < 2:
        return None
    dst = np.float32([[0, 0], [crop_w, 0], [crop_w, crop_h], [0, crop_h]])
    matrix = cv2.getPerspectiveTransform(pts, dst)
    crop = cv2.warpPerspective(
        img, matrix, (crop_w, crop_h), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC
    )
    if crop.shape[0] / max(1, crop.shape[1]) >= 1.5:
        crop = np.rot90(crop)
    return crop


def _ocr_detect_once(full: np.ndarray, ocr: OcrEngine, det_max_dim: int) -> list[OcrBox]:
    """Detect text once on a downscaled monitor, then recognise every line from native pixels.

    Detection only needs to find *where* text is, so it runs on a <= det_max_dim image.
    Recognition crops come from the full-resolution capture, so the top-of-viewport
    view tags / chart number / study date and the rulers near the cursor are all read
    sharply without separate upscaled local / viewport passes.
    """
    h, w = full.shape[:2]
    down = min(1.0, float(det_max_dim) / float(max(w, h)))
    if down < 1.0:
        det_img = cv2.resize(
            full, (max(1, int(w * down)), max(1, int(h * down))), interpolation=cv2.INTER_AREA
        )
    else:
        down = 1.0
        det_img = full

    quads = [q / down for q in ocr.detect_quads(det_img)]
    kept_quads: list[np.ndarray] = []
    crops: list[np.ndarray] = []
    for q in quads:
        crop = _crop_quad(full, q)
        if crop is not None:
            kept_quads.append(q)
            crops.append(crop)

    min_score = ocr.text_score
    boxes: list[OcrBox] = []
    for q, (text, score) in zip(kept_quads, ocr.recognize_crops(crops)):
        if score < min_score or not text.strip():
            continue
        quad = q.tolist()
        cx, cy = _box_center(quad)
        boxes.append(OcrBox(quad=quad, text=text, score=score, cx=cx, cy=cy, source_pass="native"))
    # The bare detector returns contour order; keep a deterministic reading order like RapidOCR
    boxes.sort(key=_reading_order_key)
    return boxes


def _local_window(w: int, h: int, cursor_x: float, cursor_y: float, crop_sz: int) -> tuple[int, int, int, int]:
    """Return (x0, y0, x1, y1) of a crop_sz square around the cursor, shifted to stay on screen."""
    half = crop_sz // 2
    x0 = max(0, min(w - 1, int(cursor_x - half)))
    y0 = max(0, min(h - 1, int(cursor_y - half)))
    x1 = min(w, x0 + crop_sz)
    y1 = min(h, y0 + crop_sz)
    if x1 - x0 < crop_sz and x0 > 0:
        x0 = max(0, x1 - crop_sz)
    if y1 - y0 < crop_sz and y0 > 0:
        y0 = max(0, y1 - crop_sz)
    return x0, y0, x1, y1


def _ruler_retry_targets(
    result: CaptureResult, w: int, h: int, crop_size: int
) -> tuple[list[OcrBox], list[OcrBox]]:
    """Find nearby measurement lines whose unit was read but whose ACT check failed."""
    x, y = result.cursor_rel_x, result.cursor_rel_y
    x0, y0, x1, y1 = _local_window(w, h, x, y, crop_size)
    unresolved = []
    bare = []
    possible_tags = [b for b in result.all_boxes if _RE_POSSIBLE_ACT.fullmatch(b.text.strip())]
    for box in result.all_boxes:
        if not (x0 <= box.cx < x1 and y0 <= box.cy < y1):
            continue
        if _half_x(box.cx, w) != _half_x(x, w) or _half_y(box.cy, h) != _half_y(y, h):
            continue
        if box in result.measurement_boxes or _RE_TECH_KEYWORDS.search(box.text):
            continue
        for match in _RE_MEASUREMENT.finditer(box.text):
            if not _extract_valid_measurement_cm(box, match, w, h, result.all_boxes):
                continue
            tag = _has_adjacent_act_box(box, possible_tags, w, h, min_score=0.0)
            suffix = box.text[match.end():].strip()
            if tag or _RE_POSSIBLE_ACT.fullmatch(suffix) or box.score < 0.65:
                unresolved.append(box)
                if tag:
                    unresolved.append(tag)
                break
            if _RE_MEASUREMENT.fullmatch(box.text.strip()) and not _has_adjacent_act_box(
                box, result.all_boxes, w, h, min_score=0.0
            ):
                bare.append(box)
    return unresolved, bare


def _read_extended_rulers(full: np.ndarray, bare: list[OcrBox], ocr: OcrEngine) -> list[OcrBox] | None:
    """Return None if no crop required recognition, or the recovered boxes after a reread."""
    crops = []
    targets = []
    for box in bare:
        left, top, right, bottom, height = _box_bounds(box)
        # Keep the extension inside the same viewport.
        width = full.shape[1]
        edge = width // 2 if box.cx < width / 2 else width
        end = min(edge, int(right + height * 3))
        row = full[max(0, int(top)):int(bottom)]
        suffix = row[:, int(right):end]
        if not suffix.size or np.ptp(suffix) < 12:
            continue
        crops.append(row[:, max(0, int(left)):end])
        targets.append(box)
    if not crops:
        return None
    recovered = []
    for box, (text, score) in zip(targets, ocr.recognize_crops(crops)):
        original = _RE_MEASUREMENT.fullmatch(box.text.strip())
        match = _RE_ACT_MEASUREMENT.fullmatch(text.strip())
        if match and original and score >= 0.65 and match.groups() == original.groups():
            recovered.append(OcrBox(box.quad, text, score, box.cx, box.cy, "local"))
    return recovered


def _ocr_local_retry(
    full: np.ndarray,
    cursor_x: float,
    cursor_y: float,
    config: dict[str, Any],
    ocr: OcrEngine,
    known_boxes: list[OcrBox],
) -> list[OcrBox]:
    """Re-detect an upscaled crop around the cursor and read only the text the main pass missed.

    known_boxes excludes unresolved ruler lines so they can be recognised again even
    when the first detection was correctly positioned.
    """
    h, w = full.shape[:2]
    x0, y0, x1, y1 = _local_window(w, h, cursor_x, cursor_y, int(config.get("retry_crop_size", 640)))
    local = full[y0:y1, x0:x1]
    up = float(config.get("retry_upscale", 1.5))
    if up > 1.0:
        local = cv2.resize(
            local,
            (max(1, int(local.shape[1] * up)), max(1, int(local.shape[0] * up))),
            interpolation=cv2.INTER_CUBIC,
        )
    else:
        up = 1.0
    local = np.ascontiguousarray(local)

    known = [_box_bounds(b)[:4] for b in known_boxes]
    offset = np.array([x0, y0], dtype=np.float32)
    kept_quads: list[np.ndarray] = []
    crops: list[np.ndarray] = []
    for q in ocr.detect_quads(local):
        native_q = q / up + offset
        cx, cy = (float(v) for v in native_q.mean(axis=0))
        if any(bx0 <= cx <= bx1 and by0 <= cy <= by1 for bx0, by0, bx1, by1 in known):
            continue
        crop = _crop_quad(local, q)
        if crop is not None:
            kept_quads.append(native_q)
            crops.append(crop)

    min_score = ocr.text_score
    boxes: list[OcrBox] = []
    for q, (text, score) in zip(kept_quads, ocr.recognize_crops(crops)):
        if score < min_score or not text.strip():
            continue
        quad = q.tolist()
        cx, cy = _box_center(quad)
        boxes.append(OcrBox(quad=quad, text=text, score=score, cx=cx, cy=cy, source_pass="local"))
    boxes.sort(key=_reading_order_key)
    return boxes


def _ocr_local_crop(
    monitor_img: Image.Image,
    cursor_x: float,
    cursor_y: float,
    config: dict[str, Any],
    ocr: OcrEngine,
) -> list[OcrBox]:
    """Detect + recognise an upscaled crop around the cursor (catches tiny / dim ruler labels)."""
    w, h = monitor_img.size
    x0, y0, x1, y1 = _local_window(w, h, cursor_x, cursor_y, int(config.get("local_crop_size", 960)))
    local_img = monitor_img.crop((x0, y0, x1, y1))
    up = float(config.get("upscale_local", 1.75))
    if up > 1.0:
        local_up = local_img.resize(
            (max(1, int(local_img.width * up)), max(1, int(local_img.height * up))),
            Image.Resampling.BICUBIC,
        )
    else:
        up = 1.0
        local_up = local_img
    return _transform_boxes(
        ocr.detect_image(local_up, source_pass="local"),
        scale_x=1.0 / up,
        scale_y=1.0 / up,
        offset_x=float(x0),
        offset_y=float(y0),
    )


def _finalize_capture(
    all_boxes: list[OcrBox],
    monitor_img: Image.Image | np.ndarray,
    cursor_x: float,
    cursor_y: float,
    monitor: MonitorInfo,
    config: dict[str, Any],
    include_preview: bool,
) -> CaptureResult:
    """Parse laterality, rulers, study date and chart number out of the final OCR boxes."""
    w, h = _image_size(monitor_img)
    lat_match = parse_laterality_from_boxes(all_boxes, cursor_x, cursor_y, w, h)
    side = lat_match.side
    side_source = lat_match.source
    if side is None:
        side, side_source = resolve_zone_fallback(monitor, cursor_x, cursor_y, config)

    measurements = parse_measurements_from_boxes(
        all_boxes,
        cursor_x,
        cursor_y,
        w,
        h,
        left_half_side=lat_match.left_half_side,
        right_half_side=lat_match.right_half_side,
        active_side=side,
    )
    study_date, study_date_source = parse_study_date_from_boxes(
        all_boxes, cursor_x, cursor_y, w, h
    )
    # A bare number may be an accession. Only use those when the entire screen lacks labels.
    labeled_only = any(_RE_LABELED_PID.search(b.text) for b in all_boxes)
    pid_candidates = parse_pid_candidates_from_boxes(
        all_boxes, cursor_x, cursor_y, w, h, labeled_only=labeled_only
    )
    # Two full-height columns and four quadrants can share the same laterality
    # mapping, so use the configured layout rather than inferring it from R/L.
    layout = config.get("pid_layout", "auto")
    column = [b for b in all_boxes if _half_x(b.cx, w) == _half_x(cursor_x, w)]
    viewport_boxes = [
        b for b in column if layout == "2up" or _half_y(b.cy, h) == _half_y(cursor_y, h)
    ]
    viewport_pids = parse_pid_candidates_from_boxes(
        viewport_boxes, cursor_x, cursor_y, w, h, labeled_only=labeled_only
    )
    if layout == "auto" and not viewport_pids and labeled_only and len(pid_candidates) == 1:
        sides = {match[0] for b in column if (match := _classify_laterality_box(b, w, h))}
        zone = (config.get("monitor_zones") or {}).get(str(monitor.index), "auto")
        split = zone in ("split_x_rl", "split_x_lr") or (zone == "auto" and monitor.is_5mp_portrait)
        if len(sides) == 1 or (not sides and split):
            viewport_pids = parse_pid_candidates_from_boxes(column, labeled_only=True)

    lat_boxes = [b for b in all_boxes if _classify_laterality_box(b, w, h) is not None]
    act_tag_boxes = [
        b for b in all_boxes if b.score >= 0.65 and _RE_STANDALONE_ACT.match(b.text or "")
    ]
    hi_res_boxes = [b for b in all_boxes if b.source_pass in _HI_RES_PASSES]
    meas_boxes = [
        b for b in all_boxes
        if b.score >= 0.65 and b.text.strip() and not _RE_TECH_KEYWORDS.search(b.text)
        and not (
            b.source_pass == "monitor"
            and any(_boxes_overlap_or_near(b, hb) for hb in hi_res_boxes)
        )
        and _box_has_clinical_act_measurement(b, act_tag_boxes, all_boxes, img_w=w, img_h=h)
    ]

    preview = None
    if include_preview:
        preview = _build_annotated_preview(
            _as_pil(monitor_img), all_boxes, lat_boxes, meas_boxes, cursor_x, cursor_y
        )

    return CaptureResult(
        side=side,
        side_source=side_source,
        measurements=measurements,
        study_date=study_date,
        study_date_source=study_date_source,
        pid_candidates=pid_candidates,
        viewport_pid_candidates=viewport_pids,
        all_boxes=all_boxes,
        laterality_boxes=lat_boxes,
        measurement_boxes=meas_boxes,
        monitor_info=monitor,
        cursor_rel_x=cursor_x,
        cursor_rel_y=cursor_y,
        preview_image=preview,
    )


def analyze_image_2pass(
    monitor_img: Image.Image | np.ndarray,
    cursor_x: float,
    cursor_y: float,
    monitor: MonitorInfo,
    config: dict[str, Any],
    engine: OcrEngine | None = None,
    include_preview: bool = False,
) -> CaptureResult:
    """OCR a captured monitor image and parse it for the cursor position.

    config["ocr_mode"] picks the pipeline:
      - "detect_once" (default): one detection on a downscaled monitor + native-res recognition.
      - "legacy_2pass": the original local-crop + full-monitor (+ viewport) passes.
    The name is kept for backwards compatibility with callers and the packaged selftest.
    monitor_img is a PIL image or an HxWx3 uint8 RGB array (as _grab_rgb returns).
    """
    ocr = engine or OcrEngine.get_instance()
    mode = str(config.get("ocr_mode", OCR_MODE_DETECT_ONCE))
    t0 = time.perf_counter()
    if mode == OCR_MODE_LEGACY:
        res = _analyze_legacy_passes(
            _as_pil(monitor_img), cursor_x, cursor_y, monitor, config, ocr, include_preview
        )
    else:
        mode = OCR_MODE_DETECT_ONCE
        if isinstance(monitor_img, np.ndarray):
            full = np.ascontiguousarray(monitor_img)
        else:
            rgb = monitor_img if monitor_img.mode == "RGB" else monitor_img.convert("RGB")
            full = np.ascontiguousarray(np.asarray(rgb))
        boxes = _ocr_detect_once(full, ocr, int(config.get("det_max_dim", 1600)))
        res = _finalize_capture(
            boxes, monitor_img, cursor_x, cursor_y, monitor, config, include_preview
        )
        h, w = full.shape[:2]
        unresolved, bare = _ruler_retry_targets(res, w, h, int(config.get("retry_crop_size", 640)))
        local_boxes = []
        if unresolved or not any(m.scope == "viewport" for m in res.measurements):
            known = [b for b in boxes if b not in unresolved and b not in bare]
            local_boxes = _ocr_local_retry(full, cursor_x, cursor_y, config, ocr, known)
            mode = f"{OCR_MODE_DETECT_ONCE}+local_retry"
        elif bare:
            local_boxes = _read_extended_rulers(full, bare, ocr)
            if local_boxes is not None:
                mode = f"{OCR_MODE_DETECT_ONCE}+line_reread"
        if local_boxes:
            res = _finalize_capture(
                boxes + local_boxes, monitor_img, cursor_x, cursor_y, monitor, config,
                include_preview,
            )
    res.ocr_mode = mode
    res.ocr_backend = getattr(ocr, "backend", "")
    res.elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return res


def _analyze_legacy_passes(
    monitor_img: Image.Image,
    cursor_x: float,
    cursor_y: float,
    monitor: MonitorInfo,
    config: dict[str, Any],
    ocr: OcrEngine,
    include_preview: bool,
) -> CaptureResult:
    """Original pipeline: local-crop + full-monitor OCR, plus a viewport pass if < 2 (Act) found."""
    w, h = monitor_img.size

    # Pass 1: Local high-res crop around cursor
    local_boxes = _ocr_local_crop(monitor_img, cursor_x, cursor_y, config, ocr)

    # Pass 2: Full monitor pass downscaled to <= max_monitor_dim
    max_dim = int(config.get("max_monitor_dim", 1600))
    down = min(1.0, max_dim / max(w, h))
    if down < 1.0:
        mon_scaled = monitor_img.resize(
            (max(1, int(w * down)), max(1, int(h * down))),
            Image.Resampling.BILINEAR,
        )
    else:
        down = 1.0
        mon_scaled = monitor_img
    mon_boxes = _transform_boxes(
        ocr.detect_image(mon_scaled, source_pass="monitor"),
        scale_x=1.0 / down,
        scale_y=1.0 / down,
        offset_x=0.0,
        offset_y=0.0,
    )

    all_boxes = local_boxes + mon_boxes

    lat_match = parse_laterality_from_boxes(all_boxes, cursor_x, cursor_y, w, h)
    side = lat_match.side
    side_source = lat_match.source
    if side is None:
        side, side_source = resolve_zone_fallback(monitor, cursor_x, cursor_y, config)

    measurements = parse_measurements_from_boxes(
        all_boxes,
        cursor_x,
        cursor_y,
        w,
        h,
        left_half_side=lat_match.left_half_side,
        right_half_side=lat_match.right_half_side,
        active_side=side,
    )

    # Pass 1b: If < 2 (Act) measurements found on a high-res monitor (e.g. 5MP),
    # scan the cursor's entire 4-up viewport quadrant upscaled 1.35x so distant rulers aren't lost.
    if sum(1 for c in measurements if c.is_act) < 2 and max(w, h) > max_dim:
        qx0 = 0 if cursor_x < w / 2.0 else int(w // 2)
        qx1 = int(w // 2) if cursor_x < w / 2.0 else w
        qy0 = 0 if cursor_y < h / 2.0 else int(h // 2)
        qy1 = int(h // 2) if cursor_y < h / 2.0 else h
        quad_img = monitor_img.crop((qx0, qy0, qx1, qy1))
        q_up = 1.35
        quad_scaled = quad_img.resize(
            (max(1, int(quad_img.width * q_up)), max(1, int(quad_img.height * q_up))),
            Image.Resampling.BICUBIC,
        )
        quad_boxes = _transform_boxes(
            ocr.detect_image(quad_scaled, source_pass="viewport"),
            scale_x=1.0 / q_up,
            scale_y=1.0 / q_up,
            offset_x=float(qx0),
            offset_y=float(qy0),
        )
        all_boxes = all_boxes + quad_boxes

    return _finalize_capture(
        all_boxes, monitor_img, cursor_x, cursor_y, monitor, config, include_preview
    )


def analyze_at_cursor(
    mx: int,
    my: int,
    config: dict[str, Any],
    include_preview: bool = False,
) -> CaptureResult:
    """Capture the monitor under (mx, my) and run 2-pass OCR analysis."""
    try:
        monitors = get_monitors()
        mon = find_monitor_for_point(mx, my, monitors)
        if mon is None:
            return CaptureResult(side=None, side_source="找不到螢幕", error="No monitor detected")

        t0 = time.perf_counter()
        mon_img = _grab_rgb(
            {"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height}
        )
        capture_ms = (time.perf_counter() - t0) * 1000.0
        rel_x = float(max(0, min(mon.width - 1, mx - mon.left)))
        rel_y = float(max(0, min(mon.height - 1, my - mon.top)))
        res = analyze_image_2pass(
            mon_img, rel_x, rel_y, mon, config, include_preview=include_preview
        )
        res.capture_ms = capture_ms
        return res
    except Exception as exc:
        return CaptureResult(side=None, side_source="擷取失敗", error=str(exc))


def ocr_region_snip(left: int, top: int, width: int, height: int) -> tuple[list[MeasurementCandidate], list[str]]:
    """Capture a user-selected screen rectangle, upscale 2.5x, and extract measurements."""
    if width < 8 or height < 8:
        return [], []
    img = _grab_pil({"left": int(left), "top": int(top), "width": int(width), "height": int(height)})
    up = 2.5
    up_img = img.resize(
        (max(1, int(img.width * up)), max(1, int(img.height * up))),
        Image.Resampling.BICUBIC,
    )
    ocr = OcrEngine.get_instance()
    boxes = _transform_boxes(
        ocr.detect_image(up_img, source_pass="snip"),
        scale_x=1.0 / up,
        scale_y=1.0 / up,
        offset_x=0.0,
        offset_y=0.0,
    )
    cx, cy = img.width / 2.0, img.height / 2.0
    measurements = parse_measurements_from_boxes(
        boxes, cx, cy, img.width, img.height, require_act=False
    )
    raw_texts = [b.text for b in boxes if b.text.strip()]
    return measurements, raw_texts
