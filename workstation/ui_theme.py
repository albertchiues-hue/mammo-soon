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

# Sky blue marks what can be acted on or is selected. Orange is only ever the right breast and
# violet only ever the left one: far apart for colour-blind readers too, and unlike the green,
# yellow and red of the status colours. The side is also always written out.
DARK_THEME: dict[str, str] = {
    "name": "dark",
    "surface_base": "#0B1220",
    "surface_subtle": "#131C2E",
    "surface_hover": "#22304A",
    "surface_well": "#1A2438",
    "surface_raised": "#38BDF8",
    "surface_inverse": "#38BDF8",
    "surface_inverse_hover": "#7DD3FC",
    "border_default": "#2F3D58",
    "border_strong": "#64748B",
    "border_focus": "#7DD3FC",
    "text_primary": "#F1F5F9",
    "text_secondary": "#CBD5E1",
    "text_tertiary": "#94A3B8",
    "text_disabled": "#64748B",
    "text_inverse": "#082F49",
    "text_on_accent": "#E0F2FE",
    "accent": "#38BDF8",
    "accent_soft": "#0C4A6E",
    "accent_border": "#38BDF8",
    "success": "#34D399",
    "success_soft": "#062E24",
    "success_border": "#10B981",
    "warning": "#FDE68A",
    "warning_soft": "#2B2410",
    "warning_border": "#CA8A04",
    "danger": "#FCA5A5",
    "danger_soft": "#3B1219",
    "danger_border": "#F87171",
    "side_rt": "#FB923C",
    "side_rt_fg": "#1C0A00",
    "side_rt_soft": "#2B1A10",
    "side_lt": "#A78BFA",
    "side_lt_fg": "#14072E",
    "side_lt_soft": "#1E1838",
}

LIGHT_THEME: dict[str, str] = {
    "name": "light",
    "surface_base": "#FFFFFF",
    "surface_subtle": "#F1F5F9",
    "surface_hover": "#E2E8F0",
    "surface_well": "#E2E8F0",
    "surface_raised": "#0369A1",
    "surface_inverse": "#0369A1",
    "surface_inverse_hover": "#075985",
    "border_default": "#CBD5E1",
    "border_strong": "#64748B",
    "border_focus": "#0284C7",
    "text_primary": "#0F172A",
    "text_secondary": "#334155",
    "text_tertiary": "#526077",
    "text_disabled": "#94A3B8",
    "text_inverse": "#FFFFFF",
    "text_on_accent": "#075985",
    "accent": "#0369A1",
    "accent_soft": "#E0F2FE",
    "accent_border": "#0369A1",
    "success": "#047857",
    "success_soft": "#ECFDF5",
    "success_border": "#059669",
    "warning": "#854D0E",
    "warning_soft": "#FEFCE8",
    "warning_border": "#A16207",
    "danger": "#B91C1C",
    "danger_soft": "#FEF2F2",
    "danger_border": "#DC2626",
    "side_rt": "#C2410C",
    "side_rt_fg": "#FFFFFF",
    "side_rt_soft": "#FFF1E6",
    "side_lt": "#6D28D9",
    "side_lt_fg": "#FFFFFF",
    "side_lt_soft": "#F3EEFF",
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
    f_hero = max(20, round(26 * m))
    f_prom = max(14, round(16 * m))
    f_value = max(16, round(21 * m))  # what the user enters or has to verify

    h_sm = px(24)
    h_md = px(28)
    h_lg = px(32)
    h_hero = px(42)
    h_value = px(40)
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

/* The stripe is on the side where the breast hangs on the PACS screen */
QFrame#WindowHeader[side_state="rt"] {{
    background-color: {t['side_rt_soft']};
    border-left: {px(8)}px solid {t['side_rt']};
}}

QFrame#WindowHeader[side_state="lt"] {{
    background-color: {t['side_lt_soft']};
    border-right: {px(8)}px solid {t['side_lt']};
}}

QFrame#WindowHeader[side_state="both"] {{
    border-left: {px(8)}px solid {t['side_rt']};
    border-right: {px(8)}px solid {t['side_lt']};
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
    background-color: {t['side_rt']};
    color: {t['side_rt_fg']};
    border: 2px solid {t['side_rt']};
}}

QLabel#SideHero[side_state="lt"] {{
    background-color: {t['side_lt']};
    color: {t['side_lt_fg']};
    border: 2px solid {t['side_lt']};
}}

QLabel#SideHero[side_state="both"] {{
    background-color: {t['accent_soft']};
    color: {t['text_on_accent']};
    border: 2px solid {t['accent_border']};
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

QLabel[role="badge"][large="true"] {{
    border-radius: {px(13)}px;
    min-height: {px(26)}px;
    max-height: {px(26)}px;
    padding: 0px {px(11)}px;
    font-size: {f_prom}px;
    font-weight: 700;
}}

QLabel[role="badge"][tone="rt"] {{
    background-color: {t['side_rt']};
    border: 1px solid {t['side_rt']};
    color: {t['side_rt_fg']};
}}

QLabel[role="badge"][tone="lt"] {{
    background-color: {t['side_lt']};
    border: 1px solid {t['side_lt']};
    color: {t['side_lt_fg']};
}}

QLabel[role="badge"][tone="neutral"] {{
    background-color: {t['surface_subtle']};
    border: 1px solid {t['border_default']};
    color: {t['text_secondary']};
}}

QLabel[role="badge"][tone="accent"] {{
    background-color: {t['accent_soft']};
    border: 1px solid {t['accent_border']};
    color: {t['text_on_accent']};
}}

QLabel[role="badge"][tone="success"] {{
    background-color: {t['success_soft']};
    border: 1px solid {t['success_border']};
    color: {t['success']};
}}

QLabel[role="badge"][tone="warning"] {{
    background-color: {t['warning_soft']};
    border: 1px dashed {t['warning_border']};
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
    background-color: {t['surface_hover']};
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
    font-size: {f_md}px;
    font-weight: 600;
}}

QPushButton[role="chip"][side="rt"] {{
    border-color: {t['side_rt']};
    color: {t['side_rt']};
}}

QPushButton[role="chip"][side="lt"] {{
    border-color: {t['side_lt']};
    color: {t['side_lt']};
}}

QPushButton[role="chip"][side="rt"][selected="true"] {{
    background-color: {t['side_rt']};
    border-color: {t['side_rt']};
    color: {t['side_rt_fg']};
}}

QPushButton[role="chip"][side="lt"][selected="true"] {{
    background-color: {t['side_lt']};
    border-color: {t['side_lt']};
    color: {t['side_lt_fg']};
}}

/* TextField & ComboBox */
QFrame#InputWrap {{
    background-color: {t['surface_subtle']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    min-height: {h_value}px;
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
    font-size: {f_value}px;
    font-weight: 700;
}}

QLabel#UnitSuffix {{
    color: {t['text_secondary']};
    font-size: {f_md}px;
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
    font-size: {f_base}px;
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
