"""Three-step calibration for automatic image retrieval: list, search dialog, image layout.

The user has four seconds to bring SecurView to the front; the desktop is then grabbed once and
the boxes are drawn on that still picture, so nothing is clicked or typed in SecurView.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, NamedTuple

import numpy as np
from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from workstation.local_search import (
    LineReader,
    cut,
    is_blank,
    is_securview,
    locate_selected_row,
    main_colour,
    parse_date,
    similar,
    stamp,
)
from workstation.search_calibration import Calibration, Rect, save_calibration
from workstation.search_packet import valid_identifier
from workstation.ui_theme import build_qss
from workstation.win_desktop import Desktop

DELAY_MS = 4000


class CalibrationError(ValueError):
    """The boxes cannot be used; the message tells the user what to redo."""


def _check(ok: bool, message: str) -> None:
    if not ok:
        raise CalibrationError(message)


class Step(NamedTuple):
    title: str
    instruction: str
    boxes: tuple[str, ...]


STEPS = (
    Step(
        "清單",
        "在 SecurView 開啟 Patient List，並點選一筆檢查使其反白。",
        (
            "框 Local Search 按鈕，包含文字",
            "框清單資料區，包含三欄及所有可見列，不含標題與按鈕",
            "框反白列的 Patient ID 整格內側，保留左右空白",
            "框同一反白列的 Accession Number 整格內側",
            "框同一反白列的 Study Date 整格內側",
        ),
    ),
    Step(
        "搜尋視窗",
        "在清單按 Local Search，保持搜尋視窗開啟且檢單號欄空白。",
        ("框搜尋視窗的 Search 按鈕，包含文字", "框空白 Accession number 輸入格內側，不含邊框或標籤"),
    ),
    Step(
        "初始影像版面",
        "關閉搜尋視窗，從清單雙擊一筆檢查，停在剛開啟的初始版面。",
        ("框當次影像的病歷號，只框數值並保留少許空白", "框當次影像的攝影日期，只框日期，不含時間或標籤"),
    ),
)

# ---------------------------------------------------------------- the three steps, without a GUI
# `image` is the whole desktop and `boxes` are relative to its top left.


def _small(*cells: Rect) -> bool:
    return all(c.w < 1100 and c.h < 150 for c in cells)


def calibrate_list(image: np.ndarray, desktop: Rect, program: str, boxes: list[Rect]) -> Calibration:
    button, rows, pid, accession, day = boxes
    cells = (pid, accession, day)
    _check(
        _small(*cells)
        and all(rows.contains(c) and abs(c.y - pid.y) < pid.h / 2 for c in cells)
        and not (pid.overlaps(accession) or pid.overlaps(day) or accession.overlaps(day)),
        "三格必須在資料區的同一列，且不能重疊。",
    )
    sample = stamp(cut(image, button))
    _check(similar(sample, sample), "Local Search 按鈕文字不清楚，請重框。")
    cal = Calibration(
        desktop=desktop,
        list_program=program,
        list_button=button,
        list_button_stamp=sample,
        list_rows=rows,
        pid_cell=pid,
        accession_cell=accession,
        date_cell=day,
        highlight=main_colour(cut(image, pid)),
    )
    found = locate_selected_row(cut(image, rows), cal)
    middle = pid.y + pid.h // 2 - rows.y
    _check(bool(found) and found[0].y <= middle < found[0].bottom, "請框選唯一的反白列。")
    return cal


def calibrate_dialog(cal: Calibration, image: np.ndarray, program: str, boxes: list[Rect]) -> Calibration:
    button, field = boxes
    sample = stamp(cut(image, button))
    _check(
        similar(sample, sample) and not button.overlaps(field) and is_blank(cut(image, field)),
        "請框清楚的 Search 按鈕與空白輸入格內側。",
    )
    return replace(
        cal, dialog_program=program, dialog_button=button, dialog_button_stamp=sample, dialog_input=field
    )


def calibrate_viewer(
    cal: Calibration, image: np.ndarray, program: str, boxes: list[Rect], read_line: LineReader
) -> tuple[Calibration, str, str]:
    """The calibration plus the chart number and date just read, for the user to compare."""
    pid_box, date_box = boxes
    _check(
        not similar(stamp(cut(image, cal.list_button)), cal.list_button_stamp), "請先開啟影像並停在初始版面。"
    )
    _check(_small(pid_box, date_box) and not pid_box.overlaps(date_box), "請分開框選病歷號和日期。")
    pid, day = read_line(cut(image, pid_box)), parse_date(read_line(cut(image, date_box)))
    _check(valid_identifier(pid) and day != "", "無法讀取病歷號或日期，請重框，並保留少許空白。")
    return replace(cal, viewer_program=program, viewer_pid=pid_box, viewer_date=date_box), pid, day


# ---------------------------------------------------------------- drawing boxes


class BoxPicker:
    """One full-screen pane per monitor showing the grabbed picture; boxes may go on any of them."""

    def __init__(
        self, image: np.ndarray, desktop: Rect, labels: tuple[str, ...], on_done: Callable[[list[Rect] | None], None]
    ) -> None:
        from workstation.ocr_engine import get_monitors
        from workstation.ui_snip import _find_screen_for_physical_point

        self.labels = labels
        self.boxes: list[Rect] = []
        self._on_done = on_done
        self._panes: list[_Pane] = []
        used = []
        for mon in get_monitors():
            screen, _ = _find_screen_for_physical_point(mon.left + mon.width // 2, mon.top + mon.height // 2)
            if screen is None or screen in used:
                continue
            used.append(screen)
            area = Rect(mon.left - desktop.x, mon.top - desktop.y, mon.width, mon.height)
            self._panes.append(_Pane(self, screen.geometry(), area, cut(image, area)))
        for pane in self._panes:
            pane.show()
            pane.raise_()
        if self._panes:
            self._panes[0].activateWindow()
        else:
            QTimer.singleShot(0, lambda: self.finish(None))

    @property
    def prompt(self) -> str:
        step = min(len(self.boxes), len(self.labels) - 1)
        return f"{step + 1}/{len(self.labels)}　{self.labels[step]}　|　退格鍵重框　Esc 取消"

    def add(self, rect: Rect) -> None:
        self.boxes.append(rect)
        if len(self.boxes) == len(self.labels):
            self.finish(self.boxes)
        self.repaint()

    def undo(self) -> None:
        if self.boxes:
            self.boxes.pop()
        self.repaint()

    def repaint(self) -> None:
        for pane in self._panes:
            pane.update()

    def finish(self, boxes: list[Rect] | None) -> None:
        panes, self._panes = self._panes, []
        done, self._on_done = self._on_done, None
        for pane in panes:
            pane.close()
        if done is not None:
            done(boxes)


class _Pane(QWidget):
    def __init__(self, picker: BoxPicker, geometry: QRect, area: Rect, image: np.ndarray) -> None:
        super().__init__(None)
        self._picker = picker
        self._area = area
        data = np.ascontiguousarray(image)
        self._image = QImage(
            data.tobytes(), data.shape[1], data.shape[0], data.shape[1] * 3, QImage.Format.Format_RGB888
        ).copy()
        self._start: QPoint | None = None
        self._end = QPoint()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setGeometry(geometry)

    def to_desktop(self, box: QRect) -> Rect:
        sx, sy = self._area.w / self.width(), self._area.h / self.height()
        left, top = round(box.x() * sx), round(box.y() * sy)
        right, bottom = round((box.x() + box.width()) * sx), round((box.y() + box.height()) * sy)
        return Rect(self._area.x + left, self._area.y + top, right - left, bottom - top)

    def _to_pane(self, rect: Rect) -> QRectF:
        sx, sy = self.width() / self._area.w, self.height() / self._area.h
        return QRectF((rect.x - self._area.x) * sx, (rect.y - self._area.y) * sy, rect.w * sx, rect.h * sy)

    def _dragged(self) -> QRect:
        if self._start is None:
            return QRect()
        a, b = self._start, self._end
        return QRect(min(a.x(), b.x()), min(a.y(), b.y()), abs(a.x() - b.x()), abs(a.y() - b.y()))

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawImage(self.rect(), self._image)
        p.setPen(QPen(QColor("#22C55E"), 2))
        for rect in self._picker.boxes:
            p.drawRect(self._to_pane(rect))
        if self._start is not None:
            p.setPen(QPen(QColor("#FACC15"), 2))
            p.drawRect(self._dragged())
        # Buttons are at the top and image overlays in the corners, so the prompt is in the middle
        banner = QRect(0, self.height() // 2 - 24, self.width(), 48)
        if not self._dragged().intersects(banner):
            p.fillRect(banner, QColor(12, 74, 110, 235))
            p.setPen(QColor("#FFFFFF"))
            p.setFont(QFont("Microsoft JhengHei UI", 13, QFont.Weight.Bold))
            p.drawText(banner, Qt.AlignmentFlag.AlignCenter, self._picker.prompt)
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._start = self._end = event.position().toPoint()

    def mouseMoveEvent(self, event) -> None:
        if self._start is not None:
            self._end = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._start is None:
            return
        self._end = event.position().toPoint()
        box = self._dragged().intersected(self.rect())
        self._start = None
        rect = self.to_desktop(box)
        if rect.w >= 15 and rect.h >= 8:
            self._picker.add(rect)
        self.update()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._picker.finish(None)
        elif event.key() == Qt.Key.Key_Backspace:
            self._picker.undo()


# ---------------------------------------------------------------- the dialog


class SearchCalibrationDialog(QDialog):
    def __init__(
        self,
        calibration: Calibration | None,
        desktop: Desktop,
        make_reader: Callable[[], LineReader],
        *,
        theme: str = "dark",
        picker: Callable[..., Any] = BoxPicker,
        save: Callable[[Calibration], Any] = save_calibration,
    ) -> None:
        super().__init__(None)
        self.calibration = calibration
        self._desk = desktop
        self._make_reader = make_reader
        self._picker_factory = picker
        self._save = save
        self._picker: Any = None
        self._step = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._grab)

        self.setWindowTitle("自動叫片校正")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setStyleSheet(build_qss("light" if theme == "light" else "dark", 1.0))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        shell = QFrame(self)
        shell.setObjectName("NativeWindowShell")
        outer.addWidget(shell)
        lay = QVBoxLayout(shell)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        intro = QLabel(
            "依序完成三步，請使用測試個案。按下按鈕後有 4 秒切回 SecurView，接著在靜止畫面上框選。"
            "視窗位置、解析度或版面改變後需重新校正。",
            shell,
        )
        intro.setWordWrap(True)
        intro.setObjectName("LogText")
        lay.addWidget(intro)

        self._buttons: list[QPushButton] = []
        self._states: list[QLabel] = []
        for index, step in enumerate(STEPS):
            row = QHBoxLayout()
            button = QPushButton(f"{index + 1}　{step.title}", shell)
            button.setProperty("variant", "secondary")
            button.setMinimumWidth(150)
            button.clicked.connect(lambda _=False, i=index: self.begin(i))
            row.addWidget(button)
            text = QLabel(step.instruction, shell)
            text.setObjectName("SectionHint")
            text.setWordWrap(True)
            row.addWidget(text, 1)
            state = QLabel("", shell)
            state.setObjectName("FieldLabel")
            row.addWidget(state)
            lay.addLayout(row)
            self._buttons.append(button)
            self._states.append(state)

        self.message = QLabel("", shell)
        self.message.setObjectName("LogText")
        self.message.setWordWrap(True)
        self.message.setMinimumHeight(48)
        lay.addWidget(self.message)
        close = QPushButton("關閉", shell)
        close.setProperty("variant", "primary")
        close.clicked.connect(self.close)
        lay.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self.setMinimumWidth(640)
        self._refresh()

    def _refresh(self) -> None:
        cal = self.calibration
        here = cal is not None and cal.desktop == self._desk.bounds()
        done = (here, here and cal.can_search, here and cal.can_open)
        for index, (button, state) in enumerate(zip(self._buttons, self._states)):
            state.setText("已校正" if done[index] else "未校正")
            button.setEnabled(index == 0 or bool(done[0]))
        if cal is not None and not here:
            self.message.setText("螢幕配置已變更，請從第 1 步重新校正。")

    def begin(self, step: int) -> None:
        self._step = step
        self.hide()
        self._timer.start(DELAY_MS)

    def _grab(self) -> None:
        try:
            window = self._desk.foreground()
            program = self._desk.program_of(window)
            _check(window != 0 and is_securview(program), "前景不是 SecurView 視窗，未擷取。")
            area = self._desk.bounds()
            image = self._desk.grab(area)
            _check(self._desk.foreground() == window, "擷取時視窗改變，請再試一次。")
        except CalibrationError as exc:
            self._back(str(exc))
        except Exception as exc:
            self._back(f"無法擷取畫面（{type(exc).__name__}）。")
        else:
            self._picker = self._picker_factory(
                image, area, STEPS[self._step].boxes, lambda boxes: self._apply(image, area, program.name, boxes)
            )

    def _apply(self, image: np.ndarray, area: Rect, program: str, boxes: list[Rect] | None) -> None:
        self._picker = None
        if boxes is None:
            self._back("已取消，沒有變更校正。")
            return
        try:
            cal, note = self.calibration, ""
            if self._step == 0:
                cal = calibrate_list(image, area, program, boxes)
                note = "清單已儲存，請繼續第 2 步。"
            else:
                _check(cal is not None and cal.desktop == area, "螢幕配置已變更，請從第 1 步重新校正。")
                if self._step == 1:
                    cal = calibrate_dialog(cal, image, program, boxes)
                    note = "搜尋視窗已儲存，請繼續第 3 步。"
                else:
                    cal, pid, day = calibrate_viewer(cal, image, program, boxes, self._make_reader())
                    note = f"初始版面已儲存。請核對當次影像讀值：病歷號 {pid}　攝影日期 {day}"
            self._save(cal)
        except CalibrationError as exc:
            self._back(str(exc))
        except Exception as exc:
            self._back(f"校正未儲存（{type(exc).__name__}）。")
        else:
            self.calibration = cal
            self._back(note)

    def _back(self, message: str) -> None:
        self._refresh()
        self.message.setText(message)
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)
