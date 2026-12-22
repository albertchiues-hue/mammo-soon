"""Reusable Rad Soon Design System PySide6 widgets and FlowLayout."""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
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

from workstation.ui_theme import get_theme, make_lucide_icon


def repolish(widget: QWidget) -> None:
    """Re-evaluate QSS rules after dynamic property changes."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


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
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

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
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize(0, 0)
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden():
                continue
            size = size.expandedTo(item.minimumSize())
        left, top, right, bottom = self.getContentsMargins()
        size += QSize(left + right, top + bottom)
        return size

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


class StatusDot(QWidget):
    """Status indicator: ring, diamond or disc, so that the colour is not needed to read it."""

    def __init__(self, parent: QWidget | None = None, tone: str = "accent", theme_name: str = "dark") -> None:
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
        t = get_theme(self._theme)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._tone == "warning":
            p.setPen(QPen(QColor(t["warning"]), 1.8))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(2, 2, 8, 8)
        elif self._tone == "danger":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t["danger"]))
            poly = QPainterPath()
            poly.moveTo(6.0, 1.2)
            poly.lineTo(10.8, 6.0)
            poly.lineTo(6.0, 10.8)
            poly.lineTo(1.2, 6.0)
            poly.closeSubpath()
            p.drawPath(poly)
        elif self._tone == "success":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t["success"]))
            p.drawEllipse(2, 2, 8, 8)
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t["accent"]))
            p.drawEllipse(3, 3, 6, 6)
        p.end()


class RsBadge(QLabel):
    """Pill-shaped semantic badge."""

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


class RsSegmentedControl(QFrame):
    """Pill segmented control track with wrapping fallback on narrow viewports."""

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

        # The compact one shares its line with a title, where a wrapping layout would be given only
        # the width of its longest option and stack them
        self._flow: QLayout
        if compact:
            self._flow = QHBoxLayout(self)
            self._flow.setContentsMargins(3, 3, 3, 3)
            self._flow.setSpacing(3)
        else:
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
    t = get_theme(theme_name)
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
        p.setBrush(QColor(t["text_on_accent"]))
        p.drawRoundedRect(rect, r, r)
        pen = QPen(QColor(t["accent_soft"]), max(2.2, s * 0.14))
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


class RsChoiceGroup(QWidget):
    """Section header above flow-wrapped choice chips (single or multi select)."""

    changed = Signal()

    def __init__(
        self,
        title: str,
        options: list[tuple[str, str]],
        *,
        mode: str = "single",
        hint: str = "",
        theme_name: str = "dark",
        prominent_values: set[str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.mode = mode
        self._theme = theme_name
        self._prominent_values = set(prominent_values or ())
        self._selected: list[str] = []
        self._buttons: dict[str, QPushButton] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        lbl = QLabel(title, self)
        lbl.setObjectName("SectionTitle")
        hdr.addWidget(lbl)
        hdr.addStretch(1)
        if hint:
            h_lbl = QLabel(hint, self)
            h_lbl.setObjectName("SectionHint")
            hdr.addWidget(h_lbl)
        root.addLayout(hdr)

        self._flow_host = QWidget(self)
        self._flow = FlowLayout(self._flow_host, margin=0, h_spacing=6, v_spacing=6)
        for val, text in options:
            btn = QPushButton(text, self._flow_host)
            btn.setProperty("role", "chip")
            btn.setProperty("selected", "false")
            if val in self._prominent_values:
                btn.setProperty("prominent", "true")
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
        t = get_theme(self._theme)
        for val, btn in self._buttons.items():
            is_sel = val in sel
            btn.setProperty("selected", "true" if is_sel else "false")
            if self.mode == "multi":
                btn.setIcon(_make_checkbox_icon(is_sel, self._theme, size=14))
                btn.setIconSize(QSize(14, 14))
            else:
                if is_sel:
                    side = btn.property("side")
                    ink = t[f"side_{side}_fg"] if side else t["text_on_accent"]
                    btn.setIcon(make_lucide_icon("check", ink, 13))
                    btn.setIconSize(QSize(13, 13))
                else:
                    btn.setIcon(QIcon())
            repolish(btn)

    def refresh_theme(self, theme_name: str) -> None:
        self._theme = theme_name
        self._refresh_styles()

    def set_option_visible(self, value: str, visible: bool) -> None:
        btn = self._buttons.get(value)
        if btn is not None:
            btn.setVisible(visible)
            if not visible and value in self._selected:
                self._selected.remove(value)
                self._refresh_styles()
            self._flow.invalidate()
            self._flow_host.updateGeometry()

    def visible_values(self) -> list[str]:
        return [val for val, btn in self._buttons.items() if not btn.isHidden()]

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


class RsTextField(QWidget):
    """Rounded field for one large value, with top label, optional action link and unit suffix."""

    def __init__(
        self,
        label: str,
        *,
        placeholder: str = "",
        unit: str = "",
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
        self.edit.setObjectName("RsInput")
        self.edit.setPlaceholderText(placeholder)
        self.edit.installEventFilter(self)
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


class RsBanner(QFrame):
    """Soft semantic alert banner with Lucide icon and word-wrapped text."""

    def __init__(self, tone: str = "danger", theme_name: str = "dark", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Banner")
        self._tone = tone
        self._theme = theme_name
        self.setProperty("tone", tone)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(8)

        self._icon_lbl = QLabel(self)
        self._icon_lbl.setFixedSize(16, 16)
        lay.addWidget(self._icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        self._text_lbl = QLabel("", self)
        self._text_lbl.setObjectName("BannerText")
        self._text_lbl.setProperty("tone", tone)
        self._text_lbl.setWordWrap(True)
        lay.addWidget(self._text_lbl, 1)

        self.refresh_theme(theme_name)
        self.hide()

    def refresh_theme(self, theme_name: str) -> None:
        self._theme = theme_name
        t = get_theme(theme_name)
        col = t.get(self._tone, t["danger"])
        self._icon_lbl.setPixmap(make_lucide_icon("alert", col, 15).pixmap(15, 15))

    def set_message(self, text: str) -> None:
        if not text:
            self._text_lbl.setText("")
            self.hide()
        else:
            self._text_lbl.setText(text)
            self.show()
