"""Rad Soon Design System tokens, QSS generator, QPainter Lucide icons, and Win10 DPI helpers."""

from __future__ import annotations

import ctypes
import math
from ctypes import wintypes
from dataclasses import dataclass

from workstation.ocr_engine import find_monitor_for_point, get_monitors

_SCALE_OVERRIDES = {
    "100%": 1.0,
    "125%": 1.25,
    "150%": 1.5,
    "175%": 1.75,
    "200%": 2.0,
}

DARK_THEME: dict[str, str] = {
    "name": "dark",
    "surface_base": "#0F0F0F",
    "surface_subtle": "#1A1A1A",
    "surface_hover": "#2A2A2A",
    "surface_well": "#222222",
    "surface_raised": "#DCDCDC",
    "surface_inverse": "#F5F5F5",
    "surface_inverse_hover": "#FFFFFF",
    "border_default": "#404040",
    "border_strong": "#737373",
    "border_focus": "#FFFFFF",
    "text_primary": "#F4F4F4",
    "text_secondary": "#C8C8C8",
    "text_tertiary": "#9A9A9A",
    "text_disabled": "#606060",
    "text_inverse": "#0D0D0D",
    "text_on_accent": "#0D0D0D",
    "accent": "#F4F4F4",
    "accent_soft": "#D8D8D8",
    "accent_border": "#FFFFFF",
    "success": "#F0F0F0",
    "success_soft": "#262626",
    "success_border": "#B0B0B0",
    "warning": "#E4E4E4",
    "warning_soft": "#202020",
    "warning_border": "#9A9A9A",
    "danger": "#FFFFFF",
    "danger_soft": "#2A2A2A",
    "danger_border": "#FFFFFF",
}

LIGHT_THEME: dict[str, str] = {
    "name": "light",
    "surface_base": "#FFFFFF",
    "surface_subtle": "#F2F2F2",
    "surface_hover": "#E4E4E4",
    "surface_well": "#E6E6E6",
    "surface_raised": "#1A1A1A",
    "surface_inverse": "#121212",
    "surface_inverse_hover": "#2C2C2C",
    "border_default": "#C8C8C8",
    "border_strong": "#787878",
    "border_focus": "#0E0E0E",
    "text_primary": "#0F0F0F",
    "text_secondary": "#3E3E3E",
    "text_tertiary": "#666666",
    "text_disabled": "#9E9E9E",
    "text_inverse": "#FFFFFF",
    "text_on_accent": "#FFFFFF",
    "accent": "#0F0F0F",
    "accent_soft": "#222222",
    "accent_border": "#0F0F0F",
    "success": "#141414",
    "success_soft": "#EAEAEA",
    "success_border": "#545454",
    "warning": "#242424",
    "warning_soft": "#EEEEEE",
    "warning_border": "#6E6E6E",
    "danger": "#0D0D0D",
    "danger_soft": "#E4E4E4",
    "danger_border": "#0D0D0D",
}


def get_theme(name: str | None) -> dict[str, str]:
    """Return Rad Soon color tokens for 'dark' or 'light'."""
    if str(name or "").strip().lower() == "light":
        return dict(LIGHT_THEME)
    return dict(DARK_THEME)


@dataclass(frozen=True)
class MonitorMetrics:
    """Physical monitor bounds, Windows taskbar-safe work area, and effective DPI scale."""

    index: int
    left: int
    top: int
    width: int
    height: int
    work_left: int
    work_top: int
    work_w: int
    work_h: int
    dpi: int
    scale: float


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def parse_scale_override(scale_override: str | None) -> float | None:
    """Parse explicit UI scale string like '125%' or return None for 'auto'."""
    if not scale_override:
        return None
    key = str(scale_override).strip().lower()
    if key in ("", "auto"):
        return None
    if key in _SCALE_OVERRIDES:
        return _SCALE_OVERRIDES[key]
    if key.endswith("%"):
        try:
            val = float(key[:-1]) / 100.0
            return max(0.85, min(2.25, val))
        except ValueError:
            return None
    try:
        val = float(key)
        return max(0.85, min(2.25, val))
    except ValueError:
        return None


def compute_scale_multiplier(ui_scale: str | None, screen_dpr: float) -> float:
    """Compute UI multiplier relative to Qt's native per-monitor logical DPI."""
    override = parse_scale_override(ui_scale)
    if override is None:
        return 1.0
    dpr = max(1.0, float(screen_dpr or 1.0))
    return max(0.75, min(2.0, override / dpr))


def _get_system_dpi() -> int:
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if dpi > 0:
            return dpi
    except Exception:
        pass
    return 96


def get_monitor_metrics_for_point(
    mx: int,
    my: int,
    scale_override: str | None = "auto",
) -> MonitorMetrics:
    """Resolve monitor work area (rcWork) and per-monitor DPI scale for physical (mx, my)."""
    override = parse_scale_override(scale_override)

    monitors = get_monitors()
    mon = find_monitor_for_point(mx, my, monitors)
    idx = mon.index if mon is not None else 1
    mon_left = mon.left if mon is not None else 0
    mon_top = mon.top if mon is not None else 0
    mon_w = mon.width if mon is not None else 1920
    mon_h = mon.height if mon is not None else 1080
    work_left, work_top, work_w, work_h = mon_left, mon_top, mon_w, mon_h
    dpi = _get_system_dpi()

    try:
        user32 = ctypes.windll.user32
        pt = wintypes.POINT(int(mx), int(my))
        hmon = user32.MonitorFromPoint(pt, 2)
        if hmon:
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                rm = mi.rcMonitor
                rw = mi.rcWork
                mon_left = int(rm.left)
                mon_top = int(rm.top)
                mon_w = max(320, int(rm.right - rm.left))
                mon_h = max(240, int(rm.bottom - rm.top))
                work_left = int(rw.left)
                work_top = int(rw.top)
                work_w = max(320, int(rw.right - rw.left))
                work_h = max(240, int(rw.bottom - rw.top))
            try:
                dx = wintypes.UINT(0)
                dy = wintypes.UINT(0)
                hr = ctypes.windll.shcore.GetDpiForMonitor(
                    hmon, 0, ctypes.byref(dx), ctypes.byref(dy)
                )
                if hr == 0 and int(dx.value) > 0:
                    dpi = int(dx.value)
            except Exception:
                pass
    except Exception:
        pass

    raw_scale = override if override is not None else (dpi / 96.0)
    scale = max(0.85, min(2.25, float(raw_scale)))

    return MonitorMetrics(
        index=idx,
        left=mon_left,
        top=mon_top,
        width=mon_w,
        height=mon_h,
        work_left=work_left,
        work_top=work_top,
        work_w=work_w,
        work_h=work_h,
        dpi=dpi,
        scale=scale,
    )


def compute_qt_clamped_geometry(
    cursor_x: int,
    cursor_y: int,
    avail_left: int,
    avail_top: int,
    avail_w: int,
    avail_h: int,
    desired_w: int,
    desired_h: int,
    *,
    anchor_mode: str = "cursor",
    margin: int = 12,
    min_w: int = 340,
    min_h: int = 200,
    cur_x: int | None = None,
    cur_y: int | None = None,
) -> tuple[int, int, int, int]:
    """Compute Qt logical (x, y, w, h) clamped strictly inside available screen geometry."""
    margin_x = min(max(0, margin), max(0, (avail_w - 200) // 2))
    margin_y = min(max(0, margin), max(0, (avail_h - 160) // 2))

    max_w = max(200, avail_w - 2 * margin_x)
    max_h = max(160, avail_h - 2 * margin_y)

    eff_min_w = min(max_w, max(200, min_w))
    eff_min_h = min(max_h, max(160, min_h))

    w = min(max(eff_min_w, int(desired_w)), max_w)
    h = min(max(eff_min_h, int(desired_h)), max_h)

    min_x = avail_left + margin_x
    max_x = avail_left + avail_w - w - margin_x
    min_y = avail_top + margin_y
    max_y = avail_top + avail_h - h - margin_y

    if anchor_mode == "center":
        x = avail_left + (avail_w - w) // 2
        y = avail_top + (avail_h - h) // 2
    elif anchor_mode == "preserve" and cur_x is not None and cur_y is not None:
        x = int(cur_x)
        y = int(cur_y)
    else:
        offset = 18
        x = int(cursor_x) + offset
        y = int(cursor_y) + offset
        if x + w > avail_left + avail_w - margin_x:
            x = int(cursor_x) - w - offset
        if y + h > avail_top + avail_h - margin_y:
            y = int(cursor_y) - h - offset

    x = max(min_x, min(int(x), max(min_x, max_x)))
    y = max(min_y, min(int(y), max(min_y, max_y)))
    return int(x), int(y), int(w), int(h)


def compute_clamped_bounds(
    mx: int,
    my: int,
    desired_w_css: float,
    desired_h_css: float,
    metrics: MonitorMetrics,
    *,
    anchor_mode: str = "cursor",
    margin_css: float = 12.0,
    min_w_css: float = 340.0,
    min_h_css: float = 200.0,
    cur_x: int | None = None,
    cur_y: int | None = None,
) -> tuple[int, int, int, int]:
    """Compute physical (x, y, w, h) clamped strictly inside metrics.rcWork."""
    s = max(0.85, min(2.25, float(metrics.scale)))
    return compute_qt_clamped_geometry(
        mx,
        my,
        metrics.work_left,
        metrics.work_top,
        metrics.work_w,
        metrics.work_h,
        round(desired_w_css * s),
        round(desired_h_css * s),
        anchor_mode=anchor_mode,
        margin=max(4, round(margin_css * s)),
        min_w=max(200, round(min_w_css * s)),
        min_h=max(160, round(min_h_css * s)),
        cur_x=cur_x,
        cur_y=cur_y,
    )


def build_qss(theme_name: str | None, scale_mult: float = 1.0) -> str:
    """Build complete Rad Soon Design System Qt Style Sheet."""
    t = get_theme(theme_name)
    m = max(0.75, min(2.0, float(scale_mult)))

    def px(val: float) -> int:
        return max(1, round(val * m))

    f_xs = max(9, round(11 * m))
    f_sm = max(10, round(12 * m))
    f_base = max(11, round(13 * m))
    f_md = max(12, round(15 * m))
    f_lg = max(14, round(18 * m))
    f_hero = max(18, round(20 * m))
    f_prom = max(13, round(14 * m))

    h_sm = px(24)
    h_md = px(28)
    h_lg = px(32)
    h_hero = px(36)
    h_badge = px(18)

    r_sm = px(6)
    r_md = px(10)
    r_pill_sm = h_sm // 2
    r_pill_md = h_md // 2
    r_pill_lg = h_lg // 2
    r_pill_badge = h_badge // 2

    return f"""
QWidget {{
    font-family: "Microsoft JhengHei UI", "Segoe UI", sans-serif;
    font-size: {f_base}px;
    color: {t['text_primary']};
}}

QFrame#WindowShell {{
    background-color: {t['surface_base']};
    border: 1px solid {t['border_strong']};
}}

QFrame#NativeWindowShell {{
    background-color: {t['surface_base']};
    border: none;
}}

QFrame#WindowHeader {{
    background-color: {t['surface_base']};
    border-bottom: 1px solid {t['border_default']};
}}

QFrame#ActionBar {{
    background-color: {t['surface_subtle']};
    border-top: 1px solid {t['border_default']};
}}

QFrame#Divider {{
    background-color: {t['border_default']};
    max-height: 1px;
    min-height: 1px;
    border: none;
}}

QScrollArea#BodyScroll, QWidget#BodyContent {{
    background-color: {t['surface_base']};
    border: none;
}}

QScrollBar:vertical {{
    background: transparent;
    width: {px(8)}px;
    margin: 2px 1px 2px 1px;
}}

QScrollBar::handle:vertical {{
    background: {t['border_strong']};
    border-radius: {px(4)}px;
    min-height: {px(24)}px;
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    border: none;
    height: 0px;
}}

QLabel#HeaderTitle {{
    font-size: {f_lg}px;
    font-weight: 600;
    color: {t['text_primary']};
}}

QLabel#HeaderReadout {{
    font-size: {f_md}px;
    font-weight: 600;
    color: {t['text_primary']};
}}

QLabel#SideHero {{
    font-size: {f_hero}px;
    font-weight: 700;
    min-height: {h_hero}px;
    padding: {px(2)}px {px(14)}px;
    border-radius: {r_md}px;
}}

QLabel#SideHero[side_state="rt"] {{
    background-color: {t['surface_inverse']};
    color: {t['text_inverse']};
    border: 2px solid {t['border_focus']};
}}

QLabel#SideHero[side_state="lt"] {{
    background-color: {t['surface_base']};
    color: {t['text_primary']};
    border: 2px solid {t['text_primary']};
}}

QLabel#SideHero[side_state="unknown"] {{
    background-color: {t['surface_subtle']};
    color: {t['text_secondary']};
    border: 2px dashed {t['border_strong']};
}}

QLabel#HeaderMeta, QLabel#SectionHint, QLabel#EmptyHint {{
    font-size: {f_xs}px;
    color: {t['text_tertiary']};
}}

QLabel#SectionTitle, QLabel#FieldLabel {{
    font-size: {f_sm}px;
    font-weight: 600;
    color: {t['text_secondary']};
}}

QLabel#StatusText {{
    font-size: {f_xs}px;
    font-weight: 500;
    color: {t['text_secondary']};
}}

QLabel[role="kbd"] {{
    background-color: {t['surface_well']};
    border: 1px solid {t['border_default']};
    border-radius: {r_sm}px;
    color: {t['text_secondary']};
    font-size: {f_xs}px;
    font-weight: 500;
    padding: 1px {px(5)}px;
}}

QLabel[role="badge"] {{
    border-radius: {r_pill_badge}px;
    min-height: {h_badge}px;
    max-height: {h_badge}px;
    padding: 0px {px(7)}px;
    font-size: {f_xs}px;
    font-weight: 600;
}}

QLabel[role="badge"][mono="true"] {{
    font-family: "Consolas", "Cascadia Mono", monospace;
}}

QLabel[role="badge"][tone="neutral"] {{
    background-color: {t['surface_subtle']};
    border: 1px solid {t['border_default']};
    color: {t['text_secondary']};
}}

QLabel[role="badge"][tone="accent"] {{
    background-color: {t['surface_subtle']};
    border: 2px solid {t['text_primary']};
    color: {t['text_primary']};
}}

QLabel[role="badge"][tone="success"] {{
    background-color: {t['success_soft']};
    border: 1px solid {t['success_border']};
    color: {t['success']};
}}

QLabel[role="badge"][tone="warning"] {{
    background-color: {t['warning_soft']};
    border: 1px dashed {t['border_strong']};
    color: {t['warning']};
}}

QLabel[role="badge"][tone="danger"] {{
    background-color: {t['danger_soft']};
    border: 2px solid {t['danger_border']};
    color: {t['danger']};
}}

/* Buttons */
QPushButton[variant="primary"] {{
    background-color: {t['surface_inverse']};
    color: {t['text_inverse']};
    border: 1px solid {t['surface_inverse']};
    border-radius: {r_pill_lg}px;
    min-height: {h_lg}px;
    padding: 0px {px(14)}px;
    font-weight: 600;
}}

QPushButton[variant="primary"]:hover {{
    background-color: {t['surface_inverse_hover']};
    border-color: {t['surface_inverse_hover']};
}}

QPushButton[variant="secondary"] {{
    background-color: {t['surface_base']};
    color: {t['text_primary']};
    border: 1px solid {t['border_default']};
    border-radius: {r_pill_md}px;
    min-height: {h_md}px;
    padding: 0px {px(12)}px;
    font-weight: 500;
}}

QPushButton[variant="secondary"]:hover {{
    background-color: {t['surface_hover']};
    border-color: {t['border_strong']};
}}

QPushButton[variant="secondary"][size="sm"] {{
    min-height: {h_sm}px;
    border-radius: {r_pill_sm}px;
    padding: 0px {px(10)}px;
    font-size: {f_sm}px;
}}

QPushButton[variant="ghost"] {{
    background-color: transparent;
    color: {t['text_secondary']};
    border: 1px solid transparent;
    border-radius: {r_pill_md}px;
    min-height: {h_md}px;
    padding: 0px {px(10)}px;
    font-weight: 500;
}}

QPushButton[variant="ghost"]:hover {{
    background-color: {t['surface_hover']};
    color: {t['text_primary']};
}}

QPushButton[variant="ghost"][size="sm"] {{
    min-height: {h_sm}px;
    border-radius: {r_pill_sm}px;
    padding: 0px {px(9)}px;
    font-size: {f_sm}px;
}}

QPushButton[variant="link"] {{
    background-color: transparent;
    color: {t['accent']};
    border: none;
    border-radius: {r_sm}px;
    padding: {px(2)}px {px(6)}px;
    font-size: {f_xs}px;
    font-weight: 600;
}}

QPushButton[variant="link"]:hover {{
    background-color: {t['accent_soft']};
}}

QToolButton[variant="icon"] {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {r_pill_sm}px;
    min-width: {h_sm}px;
    max-width: {h_sm}px;
    min-height: {h_sm}px;
    max-height: {h_sm}px;
    padding: 0px;
}}

QToolButton[variant="icon"]:hover {{
    background-color: {t['surface_hover']};
}}

/* SegmentedControl */
QFrame#SegmentedTrack {{
    background-color: {t['surface_well']};
    border: 1px solid {t['border_default']};
    border-radius: {r_pill_lg}px;
}}

QPushButton[role="segment"] {{
    background-color: transparent;
    color: {t['text_secondary']};
    border: none;
    border-radius: {px(13)}px;
    min-height: {px(26)}px;
    padding: 0px {px(10)}px;
    font-size: {f_sm}px;
    font-weight: 500;
}}

QPushButton[role="segment"]:hover {{
    color: {t['text_primary']};
}}

QPushButton[role="segment"][active="true"] {{
    background-color: {t['surface_raised']};
    color: {t['text_inverse']};
    font-weight: 700;
    border: 1px solid {t['border_focus']};
}}

QFrame#SegmentedTrack[compact="true"] QPushButton[role="segment"] {{
    min-height: {px(22)}px;
    border-radius: {px(11)}px;
    padding: 0px {px(8)}px;
    font-size: {f_xs}px;
}}

/* ChoiceChips */
QPushButton[role="chip"] {{
    background-color: {t['surface_base']};
    color: {t['text_primary']};
    border: 1px solid {t['border_default']};
    border-radius: {r_pill_md}px;
    min-height: {h_md}px;
    padding: {px(3)}px {px(11)}px;
    font-size: {f_sm}px;
    font-weight: 500;
}}

QPushButton[role="chip"][prominent="true"] {{
    font-size: {f_prom}px;
    font-weight: 700;
    min-height: {h_lg}px;
    border-radius: {r_pill_lg}px;
    padding: {px(4)}px {px(14)}px;
    border-width: 2px;
    border-color: {t['border_strong']};
}}

QPushButton[role="chip"]:hover {{
    background-color: {t['surface_hover']};
    border-color: {t['border_strong']};
}}

QPushButton[role="chip"][selected="true"] {{
    background-color: {t['accent_soft']};
    border: 2px solid {t['accent_border']};
    color: {t['text_on_accent']};
    font-weight: 700;
}}

QPushButton[role="chip"][mono="true"] {{
    font-family: "Consolas", "Cascadia Mono", monospace;
}}

/* TextField & ComboBox */
QFrame#InputWrap {{
    background-color: {t['surface_subtle']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    min-height: {h_lg}px;
}}

QFrame#InputWrap[focused="true"] {{
    background-color: {t['surface_base']};
    border: 2px solid {t['border_focus']};
}}

QLineEdit#RsInput {{
    background-color: transparent;
    border: none;
    color: {t['text_primary']};
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: {f_base}px;
    font-weight: 600;
}}

QLabel#UnitSuffix {{
    color: {t['text_tertiary']};
    font-size: {f_xs}px;
}}

QComboBox {{
    background-color: {t['surface_subtle']};
    color: {t['text_primary']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    min-height: {h_lg}px;
    padding: 0px {px(10)}px;
    font-size: {f_base}px;
    font-weight: 500;
}}

QComboBox:focus {{
    background-color: {t['surface_base']};
    border: 2px solid {t['border_focus']};
}}

QComboBox::drop-down {{
    border: none;
    width: {px(24)}px;
}}

QComboBox QAbstractItemView {{
    background-color: {t['surface_base']};
    color: {t['text_primary']};
    border: 1px solid {t['border_strong']};
    selection-background-color: {t['accent_soft']};
    selection-color: {t['text_on_accent']};
    outline: none;
}}

/* Banner, EmptyState, LogList, Preview */
QFrame#Banner[tone="danger"] {{
    background-color: {t['danger_soft']};
    border: 2px solid {t['danger_border']};
    border-radius: {r_md}px;
}}

QLabel#BannerText[tone="danger"] {{
    color: {t['danger']};
    font-size: {f_sm}px;
    font-weight: 600;
}}

QFrame#Banner[tone="warning"] {{
    background-color: {t['warning_soft']};
    border: 2px dashed {t['warning_border']};
    border-radius: {r_md}px;
}}

QLabel#BannerText[tone="warning"] {{
    color: {t['warning']};
    font-size: {f_sm}px;
    font-weight: 600;
}}

QFrame#EmptyState {{
    background-color: {t['surface_subtle']};
    border: 1px dashed {t['border_strong']};
    border-radius: {r_md}px;
}}

QFrame#LogList {{
    background-color: {t['surface_base']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
}}

QFrame#LogRow {{
    background-color: transparent;
    border: none;
    border-bottom: 1px solid {t['border_default']};
}}

QFrame#LogRow[last="true"] {{
    border-bottom: none;
}}

QLabel#LogText {{
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: {f_xs}px;
    color: {t['text_primary']};
}}

QLabel#PreviewBox {{
    background-color: {t['surface_subtle']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    color: {t['text_tertiary']};
    font-size: {f_sm}px;
}}

QPlainTextEdit#OcrLog {{
    background-color: {t['surface_subtle']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    color: {t['text_secondary']};
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: {f_xs}px;
    padding: {px(8)}px;
}}
"""


def make_lucide_icon(name: str, color_hex: str, size: int = 16):
    """Render a crisp 2x HiDPI anti-aliased Lucide-style QIcon using QPainter."""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

    aa = 2
    s = max(16, int(size) * aa)
    pm = QPixmap(s, s)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    col = QColor(color_hex)
    pen = QPen(col, max(1.8, s * 0.085))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)

    def pt(nx: float, ny: float) -> QPointF:
        return QPointF(nx * s, ny * s)

    if name == "close":
        p.drawLine(pt(0.24, 0.24), pt(0.76, 0.76))
        p.drawLine(pt(0.76, 0.24), pt(0.24, 0.76))
    elif name == "check":
        path = QPainterPath()
        path.moveTo(pt(0.20, 0.54))
        path.lineTo(pt(0.42, 0.76))
        path.lineTo(pt(0.82, 0.26))
        p.drawPath(path)
    elif name == "plus":
        p.drawLine(pt(0.50, 0.20), pt(0.50, 0.80))
        p.drawLine(pt(0.20, 0.50), pt(0.80, 0.50))
    elif name == "crop":
        for pts in (
            [(0.18, 0.36), (0.18, 0.18), (0.36, 0.18)],
            [(0.64, 0.18), (0.82, 0.18), (0.82, 0.36)],
            [(0.82, 0.64), (0.82, 0.82), (0.64, 0.82)],
            [(0.36, 0.82), (0.18, 0.82), (0.18, 0.64)],
        ):
            path = QPainterPath()
            path.moveTo(pt(*pts[0]))
            path.lineTo(pt(*pts[1]))
            path.lineTo(pt(*pts[2]))
            p.drawPath(path)
        p.drawLine(pt(0.32, 0.50), pt(0.68, 0.50))
    elif name in ("flip", "swap"):
        p.drawLine(pt(0.18, 0.34), pt(0.82, 0.34))
        p.drawLine(pt(0.66, 0.20), pt(0.82, 0.34))
        p.drawLine(pt(0.82, 0.34), pt(0.66, 0.48))
        p.drawLine(pt(0.82, 0.66), pt(0.18, 0.66))
        p.drawLine(pt(0.34, 0.52), pt(0.18, 0.66))
        p.drawLine(pt(0.18, 0.66), pt(0.34, 0.80))
    elif name == "sun":
        p.drawEllipse(QRectF(0.34 * s, 0.34 * s, 0.32 * s, 0.32 * s))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p.drawLine(
                QPointF((0.50 + 0.28 * math.cos(rad)) * s, (0.50 + 0.28 * math.sin(rad)) * s),
                QPointF((0.50 + 0.40 * math.cos(rad)) * s, (0.50 + 0.40 * math.sin(rad)) * s),
            )
    elif name == "moon":
        path = QPainterPath()
        path.arcMoveTo(QRectF(0.18 * s, 0.18 * s, 0.64 * s, 0.64 * s), 60)
        path.arcTo(QRectF(0.18 * s, 0.18 * s, 0.64 * s, 0.64 * s), 60, 230)
        p.drawPath(path)
    elif name == "settings":
        p.drawEllipse(QRectF(0.36 * s, 0.36 * s, 0.28 * s, 0.28 * s))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p.drawLine(
                QPointF((0.50 + 0.22 * math.cos(rad)) * s, (0.50 + 0.22 * math.sin(rad)) * s),
                QPointF((0.50 + 0.38 * math.cos(rad)) * s, (0.50 + 0.38 * math.sin(rad)) * s),
            )
    elif name == "alert":
        p.drawEllipse(QRectF(0.14 * s, 0.14 * s, 0.72 * s, 0.72 * s))
        p.drawLine(pt(0.50, 0.32), pt(0.50, 0.54))
        p.drawPoint(pt(0.50, 0.68))

    p.end()
    pm.setDevicePixelRatio(aa)
    return QIcon(pm)
