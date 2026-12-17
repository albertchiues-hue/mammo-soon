"""Chromatic Rad Soon Design System tokens, QSS, QPainter icons, DPI helpers, and widgets."""

from __future__ import annotations

import math
from typing import Any, Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLayout,
    QLayoutItem,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

_SCALE_OVERRIDES = {
    "100%": 1.0,
    "125%": 1.25,
    "150%": 1.5,
    "175%": 1.75,
    "200%": 2.0,
}

LIGHT_COLOR_THEME: dict[str, str] = {
    "name": "light",
    "surface_base": "#FFFFFF",
    "surface_subtle": "#F1F5F9",
    "surface_hover": "#E2E8F0",
    "surface_well": "#E2E8F0",
    "surface_card": "#F8FAFC",
    "surface_raised": "#0284C7",
    "border_default": "#CBD5E1",
    "border_strong": "#94A3B8",
    "border_focus": "#0284C7",
    "text_primary": "#0F172A",
    "text_secondary": "#334155",
    "text_tertiary": "#64748B",
    "text_disabled": "#94A3B8",
    "text_inverse": "#FFFFFF",
    "accent": "#0284C7",
    "accent_hover": "#0369A1",
    "accent_soft": "#E0F2FE",
    "accent_border": "#0284C7",
    "text_on_accent": "#0369A1",
    "primary_bg": "#0284C7",
    "primary_hover": "#0369A1",
    "primary_fg": "#FFFFFF",
    "success": "#059669",
    "success_soft": "#ECFDF5",
    "success_border": "#6EE7B7",
    "warning": "#D97706",
    "warning_soft": "#FFFBEB",
    "warning_border": "#FCD34D",
    "danger": "#DC2626",
    "danger_soft": "#FEF2F2",
    "danger_border": "#FCA5A5",
    "lesion_mass": "#0284C7",
    "lesion_calc": "#7C3AED",
    "lesion_asym": "#0D9488",
    "lesion_arch": "#D97706",
}

DARK_COLOR_THEME: dict[str, str] = {
    "name": "dark",
    "surface_base": "#0F172A",
    "surface_subtle": "#1E293B",
    "surface_hover": "#334155",
    "surface_well": "#1E293B",
    "surface_card": "#162032",
    "surface_raised": "#38BDF8",
    "border_default": "#334155",
    "border_strong": "#475569",
    "border_focus": "#38BDF8",
    "text_primary": "#F8FAFC",
    "text_secondary": "#CBD5E1",
    "text_tertiary": "#94A3B8",
    "text_disabled": "#64748B",
    "text_inverse": "#0F172A",
    "accent": "#38BDF8",
    "accent_hover": "#0EA5E9",
    "accent_soft": "#0C4A6E",
    "accent_border": "#38BDF8",
    "text_on_accent": "#E0F2FE",
    "primary_bg": "#0284C7",
    "primary_hover": "#0EA5E9",
    "primary_fg": "#FFFFFF",
    "success": "#34D399",
    "success_soft": "#064E3B",
    "success_border": "#10B981",
    "warning": "#FBBF24",
    "warning_soft": "#451A03",
    "warning_border": "#D97706",
    "danger": "#F87171",
    "danger_soft": "#450A0A",
    "danger_border": "#EF4444",
    "lesion_mass": "#38BDF8",
    "lesion_calc": "#A78BFA",
    "lesion_asym": "#2DD4BF",
    "lesion_arch": "#FBBF24",
}


def get_color_theme(name: str | None) -> dict[str, str]:
    """Return chromatic Rad Soon tokens for 'dark' or 'light' (default 'light')."""
    if str(name or "").strip().lower() == "dark":
        return dict(DARK_COLOR_THEME)
    return dict(LIGHT_COLOR_THEME)


def parse_scale_override(scale_override: str | None) -> float | None:
    if not scale_override:
        return None
    key = str(scale_override).strip().lower()
    if key in ("", "auto"):
        return None
    if key in _SCALE_OVERRIDES:
        return _SCALE_OVERRIDES[key]
    if key.endswith("%"):
        try:
            return max(0.85, min(2.0, float(key[:-1]) / 100.0))
        except ValueError:
            return None
    try:
        return max(0.85, min(2.0, float(key)))
    except ValueError:
        return None


def compute_scale_multiplier(ui_scale: str | None, screen_dpr: float) -> float:
    override = parse_scale_override(ui_scale)
    if override is None:
        return 1.0
    dpr = max(1.0, float(screen_dpr or 1.0))
    return max(0.75, min(2.0, override / dpr))


def compute_qt_clamped_geometry(
    avail_left: int,
    avail_top: int,
    avail_w: int,
    avail_h: int,
    desired_w: int,
    desired_h: int,
    *,
    margin: int = 16,
    min_w: int = 420,
    min_h: int = 320,
) -> tuple[int, int, int, int]:
    margin_x = min(max(0, margin), max(0, (avail_w - 240) // 2))
    margin_y = min(max(0, margin), max(0, (avail_h - 200) // 2))
    max_w = max(240, avail_w - 2 * margin_x)
    max_h = max(200, avail_h - 2 * margin_y)
    w = min(max(min(max_w, min_w), int(desired_w)), max_w)
    h = min(max(min(max_h, min_h), int(desired_h)), max_h)
    x = avail_left + max(margin_x, (avail_w - w) // 2)
    y = avail_top + max(margin_y, (avail_h - h) // 2)
    x = max(avail_left + margin_x, min(x, avail_left + avail_w - w - margin_x))
    y = max(avail_top + margin_y, min(y, avail_top + avail_h - h - margin_y))
    return int(x), int(y), int(w), int(h)


def repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def apply_color_palette(widget: QWidget, theme_name: str) -> None:
    """Align Qt Fusion QPalette roles with the active Light/Dark chromatic theme."""
    t = get_color_theme(theme_name)
    pal = QPalette(widget.palette())
    pal.setColor(QPalette.ColorRole.Window, QColor(t["surface_subtle"]))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(t["text_primary"]))
    pal.setColor(QPalette.ColorRole.Base, QColor(t["surface_base"]))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(t["surface_subtle"]))
    pal.setColor(QPalette.ColorRole.Text, QColor(t["text_primary"]))
    pal.setColor(QPalette.ColorRole.Button, QColor(t["surface_base"]))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(t["text_primary"]))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(t["accent"]))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(t["primary_fg"]))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(t["text_tertiary"]))
    pal.setColor(QPalette.ColorRole.Light, QColor(t["surface_base"]))
    pal.setColor(QPalette.ColorRole.Mid, QColor(t["border_default"]))
    pal.setColor(QPalette.ColorRole.Dark, QColor(t["border_strong"]))
    widget.setPalette(pal)
    app = QApplication.instance()
    if app is not None:
        app.setPalette(pal)


class FlowLayout(QLayout):
    """Height-for-width wrapping flow layout preventing horizontal clipping."""

    def __init__(self, parent: QWidget | None = None, margin: int = 0, h_spacing: int = 6, v_spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_space = h_spacing
        self._v_space = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def set_spacing(self, h_spacing: int, v_spacing: int) -> None:
        self._h_space = max(0, int(h_spacing))
        self._v_space = max(0, int(v_spacing))
        self.invalidate()

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        total_w = 0
        max_h = 0
        visible_count = 0
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden():
                continue
            sz = item.sizeHint()
            total_w += sz.width()
            max_h = max(max_h, sz.height())
            visible_count += 1
        if visible_count > 1:
            total_w += self._h_space * (visible_count - 1)
        left, top, right, bottom = self.getContentsMargins()
        return QSize(total_w + left + right, max_h + top + bottom)

    def minimumSize(self) -> QSize:
        size = QSize(0, 0)
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden():
                continue
            size = size.expandedTo(item.minimumSize())
        left, top, right, bottom = self.getContentsMargins()
        return size + QSize(left + right, top + bottom)

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        left, top, right, bottom = self.getContentsMargins()
        eff = rect.adjusted(left, top, -right, -bottom)
        x = eff.x()
        y = eff.y()
        line_h = 0
        max_w = max(40, eff.width())
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden():
                continue
            sz = item.sizeHint()
            item_w = min(sz.width(), max_w)
            item_h = sz.height()
            next_x = x + item_w
            if line_h > 0 and next_x > eff.right() + 1:
                x = eff.x()
                y = y + line_h + self._v_space
                next_x = x + item_w
                line_h = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), QSize(item_w, item_h)))
            x = next_x + self._h_space
            line_h = max(line_h, item_h)
        return (y + line_h - rect.y()) + bottom if line_h > 0 else (top + bottom)


def make_color_icon(name: str, color_hex: str, size: int = 16) -> QIcon:
    """Render a 2x HiDPI anti-aliased Lucide-style QIcon using QPainter."""
    aa = 2
    s = max(16, int(size) * aa)
    pm = QPixmap(s, s)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color_hex), max(1.8, s * 0.085))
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
    elif name == "trash":
        p.drawLine(pt(0.20, 0.28), pt(0.80, 0.28))
        p.drawLine(pt(0.38, 0.18), pt(0.62, 0.18))
        p.drawRoundedRect(QRectF(0.28 * s, 0.28 * s, 0.44 * s, 0.54 * s), 2.5, 2.5)
        p.drawLine(pt(0.42, 0.42), pt(0.42, 0.68))
        p.drawLine(pt(0.58, 0.42), pt(0.58, 0.68))
    elif name == "refresh":
        path = QPainterPath()
        path.arcMoveTo(QRectF(0.20 * s, 0.20 * s, 0.60 * s, 0.60 * s), 35)
        path.arcTo(QRectF(0.20 * s, 0.20 * s, 0.60 * s, 0.60 * s), 35, 275)
        p.drawPath(path)
        p.drawLine(pt(0.74, 0.20), pt(0.76, 0.36))
        p.drawLine(pt(0.76, 0.36), pt(0.60, 0.34))
    elif name == "download":
        p.drawLine(pt(0.50, 0.18), pt(0.50, 0.62))
        p.drawLine(pt(0.34, 0.48), pt(0.50, 0.64))
        p.drawLine(pt(0.66, 0.48), pt(0.50, 0.64))
        path = QPainterPath()
        path.moveTo(pt(0.20, 0.68))
        path.lineTo(pt(0.20, 0.82))
        path.lineTo(pt(0.80, 0.82))
        path.lineTo(pt(0.80, 0.68))
        p.drawPath(path)
    elif name == "send":
        path = QPainterPath()
        path.moveTo(pt(0.16, 0.48))
        path.lineTo(pt(0.84, 0.18))
        path.lineTo(pt(0.56, 0.84))
        path.lineTo(pt(0.44, 0.54))
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(pt(0.44, 0.54), pt(0.84, 0.18))
    elif name == "chart":
        p.drawLine(pt(0.18, 0.80), pt(0.84, 0.80))
        p.drawLine(pt(0.30, 0.80), pt(0.30, 0.50))
        p.drawLine(pt(0.50, 0.80), pt(0.50, 0.26))
        p.drawLine(pt(0.70, 0.80), pt(0.70, 0.40))
    elif name == "copy":
        p.drawRoundedRect(QRectF(0.34 * s, 0.34 * s, 0.48 * s, 0.48 * s), 2.5, 2.5)
        path = QPainterPath()
        path.moveTo(pt(0.64, 0.34))
        path.lineTo(pt(0.64, 0.18))
        path.lineTo(pt(0.18, 0.18))
        path.lineTo(pt(0.18, 0.64))
        path.lineTo(pt(0.34, 0.64))
        p.drawPath(path)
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


class ColorStatusDot(QWidget):
    """Chromatic semantic status indicator painted via QPainter."""

    def __init__(self, parent: QWidget | None = None, tone: str = "neutral", theme_name: str = "light") -> None:
        super().__init__(parent)
        self._tone = tone
        self._theme = theme_name
        self.setFixedSize(12, 12)

    def set_status(self, tone: str, theme_name: str | None = None) -> None:
        self._tone = tone
        if theme_name is not None:
            self._theme = theme_name
        self.update()

    def paintEvent(self, _event) -> None:
        t = get_color_theme(self._theme)
        color_map = {
            "success": t["success"],
            "warning": t["warning"],
            "danger": t["danger"],
            "accent": t["accent"],
            "neutral": t["text_tertiary"],
        }
        col = QColor(color_map.get(self._tone, t["text_tertiary"]))
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawEllipse(2, 2, 8, 8)
        p.end()


class ColorBadge(QLabel):
    def __init__(
        self,
        text: str = "",
        tone: str = "neutral",
        mono: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.setProperty("role", "badge")
        self.setProperty("tone", tone)
        self.setProperty("mono", "true" if mono else "false")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def set_tone(self, tone: str) -> None:
        self.setProperty("tone", tone)
        repolish(self)


def density_selector(parent):
    control = ColorSegmentedControl([(k, k) for k in "abcd"], compact=True, parent=parent)
    control.set_current("c")
    for button in control.findChildren(QPushButton):
        button.setAutoDefault(False)
    return control


class ColorSegmentedControl(QFrame):
    changed = Signal(str)

    def __init__(
        self,
        options: list[tuple[str, str]],
        *,
        compact: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SegmentedTrack")
        self.setProperty("compact", "true" if compact else "false")
        self._buttons: dict[str, QPushButton] = {}
        self._current: str | None = None
        self._flow = FlowLayout(self, margin=3, h_spacing=3, v_spacing=3)
        for val, lbl in options:
            btn = QPushButton(lbl, self)
            btn.setProperty("role", "segment")
            btn.setProperty("active", "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _chk=False, v=val: self.set_current(v, emit=True))
            self._flow.addWidget(btn)
            self._buttons[val] = btn
        if options:
            self.set_current(options[0][0], emit=False)

    def current(self) -> str | None:
        return self._current

    def set_current(self, value: str, *, emit: bool = False) -> None:
        if value not in self._buttons:
            return
        self._current = value
        for val, btn in self._buttons.items():
            btn.setProperty("active", "true" if val == value else "false")
            repolish(btn)
        if emit:
            self.changed.emit(value)


def _make_checkbox_icon(checked: bool, theme_name: str, size: int = 14) -> QIcon:
    t = get_color_theme(theme_name)
    aa = 2
    s = size * aa
    pm = QPixmap(s, s)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    r = 3.5 * aa
    rect = pm.rect().adjusted(aa, aa, -aa, -aa)
    if checked:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(t["accent"]))
        p.drawRoundedRect(rect, r, r)
        pen = QPen(QColor("#FFFFFF"), max(2.2, s * 0.14))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        path.moveTo(0.24 * s, 0.52 * s)
        path.lineTo(0.44 * s, 0.72 * s)
        path.lineTo(0.78 * s, 0.30 * s)
        p.drawPath(path)
    else:
        p.setPen(QPen(QColor(t["border_strong"]), aa))
        p.setBrush(QColor(t["surface_base"]))
        p.drawRoundedRect(rect, r, r)
    p.end()
    pm.setDevicePixelRatio(aa)
    return QIcon(pm)


class ColorChoiceGroup(QWidget):
    """Section/inline label + FlowLayout choice chips (single or multi select)."""

    changed = Signal()

    def __init__(
        self,
        title: str,
        options: list[tuple[str, str]],
        *,
        mode: str = "single",
        theme_name: str = "light",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.mode = mode
        self._theme = theme_name
        self._selected: list[str] = []
        self._buttons: dict[str, QPushButton] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        if title:
            lbl = QLabel(title, self)
            lbl.setObjectName("FieldLabel")
            root.addWidget(lbl)

        self._flow_host = QWidget(self)
        self._flow = FlowLayout(self._flow_host, margin=0, h_spacing=6, v_spacing=6)
        for val, text in options:
            btn = QPushButton(text, self._flow_host)
            btn.setProperty("role", "chip")
            btn.setProperty("selected", "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _chk=False, v=val: self._toggle(v))
            self._flow.addWidget(btn)
            self._buttons[val] = btn
        root.addWidget(self._flow_host)
        self._refresh_styles()

    def _toggle(self, value: str) -> None:
        if self.mode == "single":
            self._selected = [] if self._selected == [value] else [value]
        else:
            if value in self._selected:
                self._selected.remove(value)
            else:
                self._selected.append(value)
        self._refresh_styles()
        self.changed.emit()

    def _refresh_styles(self) -> None:
        sel = set(self._selected)
        t = get_color_theme(self._theme)
        for val, btn in self._buttons.items():
            is_sel = val in sel
            btn.setProperty("selected", "true" if is_sel else "false")
            if self.mode == "multi":
                btn.setIcon(_make_checkbox_icon(is_sel, self._theme, size=14))
                btn.setIconSize(QSize(14, 14))
            else:
                if is_sel:
                    btn.setIcon(make_color_icon("check", t["text_on_accent"], 13))
                    btn.setIconSize(QSize(13, 13))
                else:
                    btn.setIcon(QIcon())
            repolish(btn)

    def refresh_theme(self, theme_name: str) -> None:
        self._theme = theme_name
        self._refresh_styles()

    def buttons(self) -> dict[str, QPushButton]:
        return self._buttons

    def get(self) -> Any:
        if self.mode == "single":
            return self._selected[0] if self._selected else None
        return list(self._selected)

    def set(self, value: Any) -> None:
        if value is None or value == [] or value == "":
            self._selected = []
        elif self.mode == "single":
            v = value[0] if isinstance(value, list) else value
            self._selected = [v] if v in self._buttons else []
        else:
            vals = value if isinstance(value, list) else [value]
            self._selected = [v for v in vals if v in self._buttons]
        self._refresh_styles()

    def clear(self) -> None:
        self._selected = []
        self._refresh_styles()


class ColorTextField(QWidget):
    """32px rounded input field matching Rad Soon styling."""

    textChanged = Signal(str)

    def __init__(
        self,
        label: str,
        *,
        placeholder: str = "",
        unit: str = "",
        mono: bool = True,
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(4)
        lbl = QLabel(label, self)
        lbl.setObjectName("FieldLabel")
        hdr.addWidget(lbl)
        hdr.addStretch(1)
        if action_text:
            act_btn = QPushButton(action_text, self)
            act_btn.setProperty("variant", "link")
            act_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if on_action is not None:
                act_btn.clicked.connect(on_action)
            hdr.addWidget(act_btn)
        root.addLayout(hdr)

        self._wrap = QFrame(self)
        self._wrap.setObjectName("InputWrap")
        self._wrap.setProperty("focused", "false")
        wrap_lay = QHBoxLayout(self._wrap)
        wrap_lay.setContentsMargins(10, 0, 10, 0)
        wrap_lay.setSpacing(6)

        self.edit = QLineEdit(self._wrap)
        self.edit.setObjectName("RsInput" if mono else "RsInputUi")
        self.edit.setPlaceholderText(placeholder)
        self.edit.installEventFilter(self)
        self.edit.textChanged.connect(self.textChanged.emit)
        wrap_lay.addWidget(self.edit, 1)

        if unit:
            u = QLabel(unit, self._wrap)
            u.setObjectName("UnitSuffix")
            wrap_lay.addWidget(u)

        root.addWidget(self._wrap)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.edit:
            if event.type() == QEvent.Type.FocusIn:
                self._wrap.setProperty("focused", "true")
                repolish(self._wrap)
            elif event.type() == QEvent.Type.FocusOut:
                self._wrap.setProperty("focused", "false")
                repolish(self._wrap)
        return super().eventFilter(obj, event)

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, val: str) -> None:
        self.edit.setText(val)


class ColorBanner(QFrame):
    """Semantic alert banner with icon, text, and optional right-side action widgets."""

    def __init__(self, tone: str = "danger", theme_name: str = "light", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Banner")
        self._tone = tone
        self._theme = theme_name
        self.setProperty("tone", tone)

        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(12, 8, 12, 8)
        self._lay.setSpacing(8)

        self._icon_lbl = QLabel(self)
        self._icon_lbl.setFixedSize(16, 16)
        self._lay.addWidget(self._icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._text_lbl = QLabel("", self)
        self._text_lbl.setObjectName("BannerText")
        self._text_lbl.setProperty("tone", tone)
        self._text_lbl.setWordWrap(True)
        self._lay.addWidget(self._text_lbl, 1)

        self.actions_host = QWidget(self)
        self.actions_layout = QHBoxLayout(self.actions_host)
        self.actions_layout.setContentsMargins(0, 0, 0, 0)
        self.actions_layout.setSpacing(6)
        self.actions_host.hide()
        self._lay.addWidget(self.actions_host, 0, Qt.AlignmentFlag.AlignVCenter)

        self.refresh_theme(theme_name)
        self.hide()

    def set_tone(self, tone: str) -> None:
        self._tone = tone
        self.setProperty("tone", tone)
        self._text_lbl.setProperty("tone", tone)
        repolish(self)
        repolish(self._text_lbl)
        self.refresh_theme(self._theme)

    def refresh_theme(self, theme_name: str) -> None:
        self._theme = theme_name
        t = get_color_theme(theme_name)
        col = t.get(self._tone, t["danger"])
        icon_name = "check" if self._tone == "success" else "alert"
        self._icon_lbl.setPixmap(make_color_icon(icon_name, col, 15).pixmap(15, 15))

    def set_message(self, text: str, tone: str | None = None) -> None:
        if tone is not None:
            self.set_tone(tone)
        if not text:
            self._text_lbl.setText("")
            self.hide()
        else:
            self._text_lbl.setText(text)
            self.show()


def build_color_qss(theme_name: str | None, scale_mult: float = 1.0) -> str:
    """Build complete chromatic Rad Soon Design System QSS."""
    t = get_color_theme(theme_name)
    m = max(0.75, min(2.0, float(scale_mult)))

    def px(val: float) -> int:
        return max(1, round(val * m))

    f_xs = max(9, round(11 * m))
    f_sm = max(10, round(12 * m))
    f_base = max(11, round(13 * m))
    f_md = max(12, round(15 * m))
    f_lg = max(14, round(18 * m))
    f_kpi = max(18, round(24 * m))

    h_sm = px(24)
    h_md = px(28)
    h_lg = px(32)
    h_badge = px(20)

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

QDialog {{
    background-color: {t['surface_base']};
}}

QFrame#NativeWindowShell {{
    background-color: {t['surface_base']};
}}

QFrame#WindowHeader {{
    background-color: {t['surface_base']};
    border-bottom: 1px solid {t['border_default']};
}}

QFrame#ActionBar {{
    background-color: {t['surface_subtle']};
    border-top: 1px solid {t['border_default']};
}}

QScrollArea#BodyScroll, QWidget#BodyContent {{
    background-color: {t['surface_subtle']};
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

QFrame#SectionCard {{
    background-color: {t['surface_base']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
}}

QFrame#FindingCard {{
    background-color: {t['surface_card']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
}}

QFrame#FindingCard[has_error="true"] {{
    border: 2px solid {t['danger']};
}}

QFrame#FindingHeader {{
    border-bottom: 1px solid {t['border_default']};
}}

QFrame#StatKpiCard {{
    background-color: {t['surface_card']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
}}

QFrame#StatKpiCard[accent="true"] {{
    background-color: {t['accent_soft']};
    border: 1px solid {t['accent_border']};
}}

QLabel#HeaderTitle {{
    font-size: {f_lg}px;
    font-weight: 700;
    color: {t['text_primary']};
}}

QLabel#SectionCardTitle {{
    font-size: {f_md}px;
    font-weight: 700;
    color: {t['text_primary']};
}}

QLabel#SectionHint, QLabel#HeaderMeta {{
    font-size: {f_xs}px;
    color: {t['text_tertiary']};
}}

QLabel#FieldLabel {{
    font-size: {f_sm}px;
    font-weight: 600;
    color: {t['text_secondary']};
}}

QLabel#KpiValue {{
    font-size: {f_kpi}px;
    font-weight: 700;
    color: {t['accent']};
}}

QLabel#KpiLabel {{
    font-size: {f_xs}px;
    font-weight: 600;
    color: {t['text_secondary']};
}}

QFrame#LesionBar[lesion="mass"] {{ background-color: {t['lesion_mass']}; border-radius: 2px; }}
QFrame#LesionBar[lesion="calc"] {{ background-color: {t['lesion_calc']}; border-radius: 2px; }}
QFrame#LesionBar[lesion="asym"] {{ background-color: {t['lesion_asym']}; border-radius: 2px; }}
QFrame#LesionBar[lesion="arch"] {{ background-color: {t['lesion_arch']}; border-radius: 2px; }}

QLabel[role="badge"] {{
    border-radius: {r_pill_badge}px;
    min-height: {h_badge}px;
    max-height: {h_badge}px;
    padding: 0px {px(8)}px;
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
    border: 1px solid {t['warning_border']};
    color: {t['warning']};
}}

QLabel[role="badge"][tone="danger"] {{
    background-color: {t['danger_soft']};
    border: 1px solid {t['danger_border']};
    color: {t['danger']};
}}

QPushButton#StatsPill {{
    background-color: {t['accent_soft']};
    color: {t['text_on_accent']};
    border: 1px solid {t['accent_border']};
    border-radius: {r_pill_md}px;
    min-height: {h_md}px;
    padding: 0px {px(10)}px;
    font-size: {f_sm}px;
    font-weight: 700;
}}

QPushButton#StatsPill:hover {{
    background-color: {t['primary_bg']};
    color: {t['primary_fg']};
}}

/* Buttons */
QPushButton[variant="primary"] {{
    background-color: {t['primary_bg']};
    color: {t['primary_fg']};
    border: 1px solid {t['primary_bg']};
    border-radius: {r_pill_lg}px;
    min-height: {h_lg}px;
    padding: 0px {px(16)}px;
    font-weight: 700;
}}

QPushButton[variant="primary"]:hover {{
    background-color: {t['primary_hover']};
    border-color: {t['primary_hover']};
}}

QPushButton[variant="primary"]:disabled {{
    background-color: {t['border_default']};
    border-color: {t['border_default']};
    color: {t['text_disabled']};
}}

QPushButton[variant="secondary"] {{
    background-color: {t['surface_base']};
    color: {t['text_primary']};
    border: 1px solid {t['border_default']};
    border-radius: {r_pill_md}px;
    min-height: {h_md}px;
    padding: 0px {px(12)}px;
    font-weight: 600;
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

QPushButton[variant="danger_soft"] {{
    background-color: {t['danger_soft']};
    color: {t['danger']};
    border: 1px solid {t['danger_border']};
    border-radius: {r_pill_sm}px;
    min-height: {h_sm}px;
    padding: 0px {px(9)}px;
    font-size: {f_xs}px;
    font-weight: 700;
}}

QPushButton[variant="danger_soft"]:hover {{
    background-color: {t['danger']};
    color: #FFFFFF;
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
    border: 1px solid transparent;
    border-radius: {px(12)}px;
    min-height: {px(24)}px;
    padding: 0px {px(10)}px;
    font-size: {f_sm}px;
    font-weight: 500;
}}

QPushButton[role="segment"]:hover {{
    color: {t['text_primary']};
}}

QPushButton[role="segment"][active="true"] {{
    background-color: {t['primary_bg']};
    border: 1px solid {t['primary_bg']};
    border-radius: {px(12)}px;
    color: {t['primary_fg']};
    font-weight: 700;
}}

/* ChoiceChips */
QPushButton[role="chip"] {{
    background-color: {t['surface_base']};
    color: {t['text_primary']};
    border: 1px solid {t['border_default']};
    border-radius: {r_pill_md}px;
    min-height: {h_md}px;
    padding: {px(2)}px {px(10)}px;
    font-size: {f_sm}px;
    font-weight: 500;
}}

QPushButton[role="chip"]:hover {{
    background-color: {t['surface_hover']};
    border-color: {t['accent_border']};
}}

QPushButton[role="chip"][selected="true"] {{
    background-color: {t['accent_soft']};
    border: 2px solid {t['accent_border']};
    color: {t['text_on_accent']};
    font-weight: 700;
}}

/* TextField & ComboBox & PlainTextEdit */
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

QLineEdit#RsInputUi {{
    background-color: transparent;
    border: none;
    color: {t['text_primary']};
    font-size: {f_base}px;
    font-weight: 500;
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

QPlainTextEdit#ReportBox, QPlainTextEdit#OthersBox {{
    background-color: {t['surface_card']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    color: {t['text_primary']};
    padding: {px(8)}px;
}}

QPlainTextEdit#ReportBox {{
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: {f_base}px;
}}

QPlainTextEdit#ReportBox:focus, QPlainTextEdit#OthersBox:focus {{
    border: 2px solid {t['border_focus']};
    background-color: {t['surface_base']};
}}

/* Banner */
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
    border: 1px solid {t['warning_border']};
    border-radius: {r_md}px;
}}

QLabel#BannerText[tone="warning"] {{
    color: {t['warning']};
    font-size: {f_sm}px;
    font-weight: 600;
}}

QFrame#Banner[tone="success"] {{
    background-color: {t['success_soft']};
    border: 1px solid {t['success_border']};
    border-radius: {r_md}px;
}}

QLabel#BannerText[tone="success"] {{
    color: {t['success']};
    font-size: {f_sm}px;
    font-weight: 600;
}}

QTableWidget {{
    background-color: {t['surface_base']};
    border: 1px solid {t['border_default']};
    border-radius: {r_md}px;
    gridline-color: {t['border_default']};
    color: {t['text_primary']};
}}

QHeaderView::section {{
    background-color: {t['surface_subtle']};
    color: {t['text_secondary']};
    border: none;
    border-bottom: 1px solid {t['border_default']};
    padding: {px(6)}px {px(8)}px;
    font-weight: 600;
}}

QCheckBox {{
    spacing: {px(6)}px;
    color: {t['text_primary']};
}}
"""
