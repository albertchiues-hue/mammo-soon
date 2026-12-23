"""A drawn SecurView screen that reacts to keys and clicks, on a simulated clock.

Implements workstation.win_desktop.Desktop. Behaviour can be bent per test through the public
attributes, and `at(seconds_after_search, action)` schedules changes.
"""

from __future__ import annotations

from typing import Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from workstation.search_calibration import Calibration, Rect
from workstation.ui_search_calibrate import calibrate_dialog, calibrate_list
from workstation.win_desktop import VK_G, VK_HYPHEN, VK_TAB, Program

BOUNDS = Rect(-200, 0, 1400, 700)
LIST_BUTTON = Rect(20, 20, 120, 30)
ROWS = Rect(20, 100, 700, 240)
ROW_H = 24
PID, ACC, DAY = Rect(40, 0, 130, ROW_H), Rect(220, 0, 170, ROW_H), Rect(440, 0, 130, ROW_H)
DIALOG_BUTTON = Rect(500, 520, 90, 30)
DIALOG_INPUT = Rect(300, 470, 200, 26)
VIEW_PID, VIEW_DAY = Rect(950, 20, 160, 26), Rect(950, 60, 160, 26)

WHITE, INK, BLUE = (250, 250, 250), (20, 20, 20), (30, 90, 200)
LIST, DIALOG, VIEWER, NOTEPAD = 1, 2, 3, 9
_FONT = ImageFont.load_default(size=16)


class FakeSecurView:
    def __init__(self) -> None:
        self.t = 100.0
        self.front = VIEWER
        self.dialog_open = False
        self.list_shown = False
        self.typed = ""
        self.focused = False
        self.rows = [("1000001", "900001", "2026-01-01"), ("1000002", "900002", "2026-01-02")]
        self.selected: int | None = 1
        # What Local Search will show at the top, and what opening it shows
        self.found = ("0012345", "123456789001", "2026-12-17")
        self.viewed: tuple[str, str] | None = None
        self.viewer_shows = ("7777777", "2020-01-01")
        self.dialog_delay = 0.2
        self.result_delay = 0.4
        self.open_delay = 0.5
        self.mouse = (0, 0)
        self.held = False
        self.escape = False
        self.cover_row = False
        self.keys: list[int] = []
        self.clicks: list[tuple[float, tuple[int, int]]] = []
        self.on_grab: Callable[[Rect], None] | None = None
        self.on_move: Callable[[], None] | None = None
        self.searched_at: float | None = None
        self.released = 0
        self._drawn_state: object = None
        self._drawn = np.empty(0)
        self._events: list[tuple[float, Callable[[], None]]] = []

    # --- scripting ---
    def after(self, seconds: float, action: Callable[[], None]) -> None:
        self._events.append((self.t + seconds, action))

    def _advance(self, to: float) -> None:
        while due := [e for e in self._events if e[0] <= to]:
            event = min(due, key=lambda e: e[0])
            self._events.remove(event)
            self.t = max(self.t, event[0])
            event[1]()
        self.t = max(self.t, to)

    def set(self, **changes: object) -> Callable[[], None]:
        return lambda: [setattr(self, k, v) for k, v in changes.items()] and None

    def show_result(self) -> None:
        self.dialog_open = False
        self.front = LIST
        if self.found is not None:
            self.rows = [self.found]
            self.selected = 0

    # --- drawing ---
    def picture(self) -> np.ndarray:
        state = (self.list_shown, tuple(self.rows), self.selected, self.dialog_open, self.typed, self.viewer_shows)
        if state != self._drawn_state:
            self._drawn_state, self._drawn = state, self._draw()
        return self._drawn

    def _draw(self) -> np.ndarray:
        img = Image.new("RGB", (BOUNDS.w, BOUNDS.h), (60, 60, 60))
        d = ImageDraw.Draw(img)

        def box(r: Rect, fill: tuple[int, int, int], text: str = "", ink: tuple[int, int, int] = INK) -> None:
            d.rectangle((r.x, r.y, r.right - 1, r.bottom - 1), fill=fill)
            if text:
                d.text((r.x + 8, r.y + 3), text, fill=ink, font=_FONT)

        if self.list_shown:
            box(LIST_BUTTON, (225, 225, 225), "Local Search")
            box(ROWS, WHITE)
            for i, row in enumerate(self.rows):
                chosen = i == self.selected
                band = Rect(ROWS.x, ROWS.y + i * ROW_H, ROWS.w, ROW_H)
                box(band, BLUE if chosen else WHITE)
                for cell, text in zip((PID, ACC, DAY), row):
                    place = Rect(cell.x, band.y, cell.w, ROW_H)
                    box(place, BLUE if chosen else WHITE, text, WHITE if chosen else INK)
        else:
            box(VIEW_PID, (0, 0, 0), self.viewer_shows[0], WHITE)
            box(VIEW_DAY, (0, 0, 0), self.viewer_shows[1], WHITE)
        if self.dialog_open:
            box(Rect(280, 440, 340, 130), (235, 235, 235))
            box(DIALOG_INPUT, WHITE, self.typed)
            box(DIALOG_BUTTON, (225, 225, 225), "Search")
        return np.asarray(img)

    # --- Desktop ---
    def bounds(self) -> Rect:
        return BOUNDS

    def grab(self, rect: Rect) -> np.ndarray:
        if self.on_grab is not None:
            self.on_grab(rect)
        local = rect.moved(-BOUNDS.x, -BOUNDS.y)
        return self.picture()[local.y:local.bottom, local.x:local.right].copy()

    def foreground(self) -> int:
        return self.front

    def window_at(self, point: tuple[int, int]) -> int:
        local = (point[0] - BOUNDS.x, point[1] - BOUNDS.y)
        if self.cover_row and self.searched_at is not None and ROWS.y <= local[1] < ROWS.bottom:
            return NOTEPAD
        return self.front

    def owner_of(self, window: int) -> int:
        return LIST if window == DIALOG else window

    def process_of(self, window: int) -> int:
        return {LIST: 10, DIALOG: 10, VIEWER: 11, NOTEPAD: 99}.get(window, 0)

    def program_of(self, window: int) -> Program:
        return {
            LIST: Program("PatientList", "SecurView"),
            DIALOG: Program("PatientList", "SecurView"),
            VIEWER: Program("MammoViewer", "SecurView"),
            NOTEPAD: Program("notepad", "Windows"),
        }.get(window, Program("", ""))

    def input_held(self) -> bool:
        return self.held

    def escape_held(self) -> bool:
        return self.escape

    def caps_lock(self) -> bool:
        return False

    def press(self, key: int, shift: bool = False) -> None:
        self.keys.append(key)
        if key == VK_G and not self.dialog_open:
            self.after(0.1, self.set(list_shown=True, front=LIST))
        elif key == VK_TAB:
            self.focused = True
        elif self.dialog_open and self.focused:
            self.typed += "-" if key == VK_HYPHEN else chr(key)

    def move(self, point: tuple[int, int]) -> bool:
        self.mouse = point
        if self.on_move is not None:
            self.on_move()
        return True

    def cursor(self) -> tuple[int, int]:
        return self.mouse

    def click(self) -> None:
        self.clicks.append((self.t, self.mouse))
        x, y = self.mouse[0] - BOUNDS.x, self.mouse[1] - BOUNDS.y

        def inside(r: Rect) -> bool:
            return r.x <= x < r.right and r.y <= y < r.bottom

        if self.dialog_open and inside(DIALOG_BUTTON):
            self.searched_at = self.t
            self.after(self.result_delay, self.show_result)
        elif self.list_shown and not self.dialog_open and inside(LIST_BUTTON):
            self.typed, self.focused = "", False
            self.after(self.dialog_delay, self.set(dialog_open=True, front=DIALOG))
        elif self.list_shown and inside(ROWS) and len(self.row_clicks) == 2:
            row = self.rows[(y - ROWS.y) // ROW_H]
            self.after(
                self.open_delay,
                self.set(list_shown=False, front=VIEWER, viewer_shows=self.viewed or (row[0], row[2])),
            )

    def double_click_s(self) -> float:
        return 0.5

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self._advance(self.t + seconds)

    def release(self) -> None:
        self.released += 1

    @property
    def row_clicks(self) -> list[float]:
        top, bottom = ROWS.y + BOUNDS.y, ROWS.bottom + BOUNDS.y
        return [t for t, (_, y) in self.clicks if top <= y < bottom]


def calibration() -> Calibration:
    """Calibrated through the same functions the calibration window uses."""
    from dataclasses import replace

    desk = FakeSecurView()
    desk.list_shown, desk.front = True, LIST
    row = ROWS.y + ROW_H
    cells = [Rect(c.x, row, c.w, c.h) for c in (PID, ACC, DAY)]
    cal = calibrate_list(desk.picture(), BOUNDS, "PatientList", [LIST_BUTTON, ROWS, *cells])
    desk.dialog_open = True
    cal = calibrate_dialog(cal, desk.picture(), "PatientList", [DIALOG_BUTTON, DIALOG_INPUT])
    return replace(cal, viewer_program="MammoViewer", viewer_pid=VIEW_PID, viewer_date=VIEW_DAY)


class LineReader:
    """Reads the drawn text exactly by comparing with a drawing of every expected text."""

    def __init__(self, *texts: str) -> None:
        self.texts = texts
        self.calls = 0
        self.override: Callable[[int, str], str] | None = None

    def __call__(self, image: np.ndarray) -> str:
        self.calls += 1
        ink = self._ink(image)
        answer, closest = "", 0.01
        for text in self.texts:
            drawn = Image.new("RGB", (image.shape[1], image.shape[0]), (0, 0, 0))
            ImageDraw.Draw(drawn).text((8, 3), text, fill=WHITE, font=_FONT)
            difference = float(np.abs(ink - self._ink(np.asarray(drawn))).mean())
            if difference < closest:
                answer, closest = text, difference
        return self.override(self.calls, answer) if self.override else answer

    @staticmethod
    def _ink(image: np.ndarray) -> np.ndarray:
        distance = np.abs(image.astype(int).sum(axis=2) - int(image[1, 1].astype(int).sum()))
        return distance / max(1, distance.max())
