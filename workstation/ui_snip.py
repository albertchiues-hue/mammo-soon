"""Fullscreen translucent PySide6 region snipping overlay for manual ruler capture."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from workstation.ocr_engine import find_monitor_for_point, get_monitors


def _find_screen_for_physical_point(cursor_x: int, cursor_y: int):
    screens = QGuiApplication.screens()
    monitors = get_monitors()
    mon = find_monitor_for_point(cursor_x, cursor_y, monitors)

    if mon is not None:
        best = None
        best_dist = 10**12
        for scr in screens:
            g = scr.geometry()
            dpr = scr.devicePixelRatio() or 1.0
            sx = round(g.x() * dpr)
            sy = round(g.y() * dpr)
            sw = round(g.width() * dpr)
            sh = round(g.height() * dpr)
            dist = abs(sx - mon.left) + abs(sy - mon.top) + abs(sw - mon.width) + abs(sh - mon.height)
            if dist < best_dist:
                best_dist = dist
                best = scr
        if best is not None and best_dist <= 32:
            return best, mon

    scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
    return scr, mon


class SnipOverlay(QWidget):
    """Modal drag-rectangle overlay spanning the monitor containing the cursor."""

    def __init__(
        self,
        _parent: QWidget | None,
        cursor_x: int,
        cursor_y: int,
        on_done: Callable[[tuple[int, int, int, int] | None], None],
    ) -> None:
        super().__init__(None)
        self._on_done = on_done
        self._dragging = False
        self._start = QPoint()
        self._current = QPoint()
        self._finished = False

        scr, mon = _find_screen_for_physical_point(cursor_x, cursor_y)
        if scr is None:
            self._finish(None)
            return

        self._dpr = float(scr.devicePixelRatio() or 1.0)
        geom = scr.geometry()
        if mon is not None:
            self._phys_left = mon.left
            self._phys_top = mon.top
        else:
            self._phys_left = round(geom.x() * self._dpr)
            self._phys_top = round(geom.y() * self._dpr)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowOpacity(0.32)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setGeometry(geom)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Dim backdrop
        p.fillRect(self.rect(), QColor(19, 19, 20))

        # Top-center Rad Soon pill banner
        msg = "請拖曳框選尺標數字區域（放開立即辨識，按 ESC 或右鍵取消）"
        font = QFont("Microsoft JhengHei UI", 11, QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(msg)
        th = fm.height()

        pad_x = 18
        pad_y = 9
        box_w = min(max(120, self.width() - 32), tw + 2 * pad_x)
        box_h = th + 2 * pad_y
        box_x = max(16, (self.width() - box_w) // 2)
        box_y = 18

        pill_rect = QRectF(box_x, box_y, box_w, box_h)
        p.setPen(QPen(QColor(255, 255, 255), 2.0))
        p.setBrush(QColor(16, 16, 18))
        p.drawRoundedRect(pill_rect, box_h / 2.0, box_h / 2.0)

        p.setPen(QColor(255, 255, 255))
        elided = fm.elidedText(msg, Qt.TextElideMode.ElideRight, box_w - 16)
        p.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, elided)

        if self._dragging:
            sel = QRect(self._start, self._current).normalized()
            if sel.width() > 1 and sel.height() > 1:
                p.setBrush(QColor(255, 255, 255, 36))
                p.setPen(QPen(QColor(255, 255, 255), 2.0))
                p.drawRect(sel)
                if sel.width() > 4 and sel.height() > 4:
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(QColor(0, 0, 0), 1.0))
                    p.drawRect(sel.adjusted(2, 2, -2, -2))

        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._finish(None)
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._start = event.position().toPoint()
            self._current = self._start
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self._current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return
        self._dragging = False
        sel = QRect(self._start, event.position().toPoint()).normalized()
        phys_w = round(sel.width() * self._dpr)
        phys_h = round(sel.height() * self._dpr)
        if phys_w < 10 or phys_h < 10:
            self._finish(None)
            return
        phys_x = self._phys_left + round(sel.x() * self._dpr)
        phys_y = self._phys_top + round(sel.y() * self._dpr)
        self._finish((phys_x, phys_y, phys_w, phys_h))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._finish(None)

    def closeEvent(self, event) -> None:
        super().closeEvent(event)
        if not self._finished:  # Alt+F4, or a new capture
            self._finished = True
            self._on_done(None)

    def _finish(self, rect: tuple[int, int, int, int] | None) -> None:
        if self._finished:
            return
        self._finished = True
        self.close()
        self._on_done(rect)
