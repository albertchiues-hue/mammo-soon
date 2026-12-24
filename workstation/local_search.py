"""Open one patient's images in SecurView through Patient List > Local Search.

This is the tested procedure of tools/LocalSearchTrial.ps1 without its window: press G if the
images are in front, click Local Search, type the accession, click Search, and double-click
the first row. The checks that keep the wrong patient from being opened are unchanged:

* before the double-click, the first row must be the only selected row, must have changed
  since before the search, and its chart number must be read twice, from two separate screen
  grabs, as exactly the requested one. The row is compared once more right before the click.
* after it, the chart number and study date on the images must be read twice the same and
  match the request. Anything else is reported as a failure that needs a human.

What differs from the trial is the waiting between Search and the double-click. The trial
slept for fixed times (100 ms before looking, 100 ms between the two readings, 100 ms on the
row). Here every step waits for the state it needs and goes on as soon as it is there.

Any doubt raises SearchStopped, so a missing window, a covered button, a moved mouse or an
unreadable number ends the search without a click.
"""

from __future__ import annotations

import datetime
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, NamedTuple

import numpy as np

from workstation.search_calibration import Calibration, Rect
from workstation.search_packet import SearchRequest, valid_identifier
from workstation.win_desktop import VK_G, VK_HYPHEN, VK_TAB, Desktop, Program

LineReader = Callable[[np.ndarray], str]


class SearchStopped(Exception):
    """The search cannot go on safely. The message is shown to the user."""


class SearchCancelled(SearchStopped):
    """The user held Esc."""


class SearchSuperseded(SearchStopped):
    """RIS moved on, or opening was switched off, before the first click on the patient."""


_MOVED_ON = "RIS 已換下一筆或接收已暫停，略過這次開片。"
_LEFT_IN_RIS = "右機回覆 RIS 已不是同一筆，略過這次開片。"


# ---------------------------------------------------------------- text

_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_RE_YMD = re.compile(r"(\d{4})([-/.])(\d{1,2})\2(\d{1,2})|(\d{4})(\d{2})(\d{2})")
_RE_DMY = re.compile(r"(\d{1,2})(-?)([a-z]{3})\2(\d{4})", re.IGNORECASE)
_RE_MDY = re.compile(r"([a-z]{3})(?:-(\d{1,2})-|(\d{1,2}),)(\d{4})", re.IGNORECASE)


def parse_date(text: str) -> str:
    """A date as SecurView may show it, as yyyy-MM-dd; "" when it is not exactly one date."""
    value = re.sub(r"(?<=[0-9])[一—–－](?=[0-9])", "-", str(text or ""))
    if m := _RE_YMD.fullmatch(value):
        year, month, day = (m[1], m[3], m[4]) if m[1] else (m[5], m[6], m[7])
    elif m := _RE_DMY.fullmatch(value):
        day, month, year = m[1], _MONTHS.get(m[3].lower(), 0), m[4]
    elif m := _RE_MDY.fullmatch(value):
        month, day, year = _MONTHS.get(m[1].lower(), 0), m[2] or m[3], m[4]
    else:
        return ""
    try:
        return datetime.date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return ""


# ---------------------------------------------------------------- pixels
# Images are height x width x 3 RGB arrays. Button samples ("stamps") are byte compatible with
# the trial's, so its calibration can be used as it is.


def grey(image: np.ndarray) -> np.ndarray:
    return image.astype(np.int32) @ np.array([3, 6, 1], dtype=np.int32) // 10


def stamp(image: np.ndarray) -> bytes:
    return grey(image[::2, ::2]).astype(np.uint8).tobytes()


def similar(a: bytes, b: bytes) -> bool:
    """Two samples of the same button (normalised correlation above 0.92 and enough contrast)."""
    if len(a) != len(b) or len(a) < 40:
        return False
    x = np.frombuffer(a, dtype=np.uint8).astype(np.float64)
    y = np.frombuffer(b, dtype=np.uint8).astype(np.float64)
    x -= x.mean()
    y -= y.mean()
    xx, yy = float(x @ x), float(y @ y)
    return xx > 100 * len(a) and yy > 100 * len(a) and float(x @ y) > 0.92 * (xx * yy) ** 0.5


def main_colour(image: np.ndarray) -> tuple[int, int, int]:
    red, green, blue = Counter(map(tuple, image[::2, ::2].reshape(-1, 3).tolist())).most_common(1)[0][0]
    return red, green, blue


def is_blank(image: np.ndarray) -> bool:
    background = int(grey(np.array([main_colour(image)]))[0])
    return int((np.abs(grey(image) - background) > 50).sum()) < 5


def has_text(image: np.ndarray) -> bool:
    """Text rather than an empty field with a blinking caret, which is only a few columns wide."""
    background = int(grey(np.array([main_colour(image)]))[0])
    ink = np.abs(grey(image) - background) > 50
    return int((ink.sum(axis=0) >= 2).sum()) >= 5


def _sample_columns(cell: Rect, rows: Rect, count: int) -> np.ndarray:
    return cell.x - rows.x + np.arange(count) * cell.w // count


def locate_selected_row(table: np.ndarray, cal: Calibration) -> list[Rect] | None:
    """The chart number, accession and date cells of the one selected row, relative to `table`.

    [] means that a populated list clearly has no selected row. None means unclear: nothing
    recognisable, several or partly highlighted rows, or a row of the wrong height.
    """
    height = table.shape[0]
    highlight = np.array(cal.highlight, dtype=np.int32)
    hits = np.stack(
        [
            (np.abs(table[:, _sample_columns(c, cal.list_rows, 24)].astype(np.int32) - highlight).sum(axis=2) < 42)
            .sum(axis=1)
            for c in cal.cells
        ]
    )
    selected = (hits >= 10).all(axis=0)
    partly = ~selected & (hits >= 8).any(axis=0)

    bands: list[tuple[int, int]] = []
    start, partial_run, partial = -1, 0, False
    for y in range(height + 1):
        inside = y < height and bool(selected[y])
        partial_run = partial_run + 1 if y < height and partly[y] else 0
        partial |= partial_run >= 3
        if inside and start < 0:
            start = y
        elif not inside and start >= 0:
            if y - start >= 3:
                bands.append((start, y - start))
            start = -1

    if partial:
        return None
    if not bands:
        return [] if _is_plain_list(table, cal) else None
    row_height = cal.pid_cell.h
    if len(bands) != 1 or not row_height * 0.62 <= bands[0][1] <= row_height * 1.55:
        return None
    top, band = bands[0]
    return [Rect(c.x - cal.list_rows.x, top, c.w, band) for c in cal.cells]


def _is_plain_list(table: np.ndarray, cal: Calibration) -> bool:
    """Dark text on a light background in all three columns: a blank or covered list is not."""
    for cell in cal.cells:
        values = grey(table[::2, _sample_columns(cell, cal.list_rows, 48)])
        light = (values >= 145).sum(axis=1) >= 26
        inked = light & ((values < 110).sum(axis=1) >= 2)
        # Of every second line, as in the trial: nine lines in ten have to be light, so a list that
        # is partly covered or not drawn completely does not pass for one without a selection
        if light.sum() < 0.45 * table.shape[0] or inked.sum() < 3:
            return False
    return True


def cut(image: np.ndarray, rect: Rect) -> np.ndarray:
    return image[rect.y:rect.bottom, rect.x:rect.right]


def prepare_line(image: np.ndarray) -> np.ndarray | None:
    """One line of light or dark text as black on white, trimmed and enlarged for OCR."""
    values = grey(image)
    distance = np.abs(values - int(values[image.shape[0] // 2, min(1, image.shape[1] - 1)]))
    columns = np.flatnonzero((distance > 45).any(axis=0))
    rows = np.flatnonzero((distance > 45).sum(axis=1) >= 2)
    if len(columns) == 0 or len(rows) == 0:
        return None
    ink = distance[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]
    line = np.clip(255 - 2 * ink, 0, 255).astype(np.uint8)
    pad = max(3, line.shape[0] // 4)
    line = np.pad(line, pad, constant_values=255)
    from PIL import Image

    scale = max(1.0, 48 / line.shape[0])
    size = (max(1, round(line.shape[1] * scale)), max(1, round(line.shape[0] * scale)))
    enlarged = np.asarray(Image.fromarray(line).resize(size, Image.Resampling.BICUBIC))
    return np.repeat(enlarged[:, :, None], 3, axis=2)


def rapidocr_line_reader(min_score: float = 0.8) -> LineReader:
    """Read a line with the OCR engine the workstation already uses; "" when unsure."""
    from workstation.ocr_engine import OcrEngine

    engine = OcrEngine.get_instance()

    def read(image: np.ndarray) -> str:
        line = prepare_line(image)
        if line is None:
            return ""
        results = engine.recognize_crops([line])
        if not results or results[0][1] < min_score:
            return ""
        return re.sub(r"\s+", "", results[0][0])

    return read


# ---------------------------------------------------------------- the search


@dataclass(frozen=True)
class Timing:
    """Seconds. Waits end as soon as the expected state is seen; timeouts end the search."""

    poll: float = 0.015
    window_timeout: float = 5.5
    foreign_window_grace: float = 0.3
    # Fixed: whether the dialog has keyboard focus cannot be seen on the screen
    dialog_settle: float = 0.15
    focus_settle: float = 0.075
    key_gap: float = 0.005
    typed_stable: float = 0.06
    typed_timeout: float = 1.5
    unselected_stable: float = 0.25
    result_timeout: float = 6.1
    # The new first row has to look the same this long; its two readings are this far apart
    row_stable: float = 0.04
    pointer_timeout: float = 0.25
    click_gap: float = 0.05
    viewer_reread: float = 0.3
    viewer_timeout: float = 10.0


class Row(NamedTuple):
    cells: list[Rect]
    stamps: tuple[bytes, ...]
    pid_image: np.ndarray


@dataclass
class SearchOutcome:
    """What happened. `summary` has no patient data and may go into notifications."""

    status: str  # "opened" | "found" | "superseded" | "cancelled" | "failed"
    summary: str
    detail: str = ""
    double_clicked: bool = False
    # False when SecurView may be left in a state (open dialog, unverified images) a human should see
    safe_to_continue: bool = True
    marks: dict[str, float] = field(default_factory=dict)

    @property
    def search_to_click_ms(self) -> int | None:
        if "search" not in self.marks or "double_click" not in self.marks:
            return None
        return round((self.marks["double_click"] - self.marks["search"]) * 1000)


_HELPERS = re.compile(r"Barcode|BackgroundScreen|AutoFetcher|XAppInterface", re.IGNORECASE)


def is_securview(program: Program) -> bool:
    return program.product.casefold() == "securview" and not _HELPERS.search(program.name)


class LocalSearch:
    """Runs one request at a time on a calibrated SecurView screen."""

    def __init__(self, desktop: Desktop, read_line: LineReader, timing: Timing = Timing()) -> None:
        self._desk = desktop
        self._read_line = read_line
        self._t = timing

    def run(
        self,
        cal: Calibration,
        request: SearchRequest,
        *,
        open_images: bool = True,
        superseded: Callable[[], bool] = lambda: False,
        may_open: Callable[[], bool] = lambda: True,
        begin_opening: Callable[[], bool] | None = None,
        ris_has_left: Callable[[], bool] = lambda: False,
    ) -> SearchOutcome:
        """`may_open` is asked again before each click on the patient: the user may switch opening
        off during the search. `begin_opening` is the last question before the first click; False
        means called off, and after True nobody may report the search as cancelled any more.
        `ris_has_left` asks the right PC and may take a moment, so it comes before the mouse is moved to
        the patient. Only True, its express word that RIS shows another order, ends the search."""
        run = _Run(self._desk, self._read_line, self._t, cal, request, superseded, may_open,
                   begin_opening or (lambda: not superseded()), ris_has_left)
        try:
            summary, detail = run.execute(open_images)
            return SearchOutcome(
                "opened" if run.double_clicked else "found", summary, detail, run.double_clicked, True, run.marks
            )
        except SearchSuperseded as exc:
            return SearchOutcome("superseded", str(exc), "", False, not run.touched or run.at_rest(), run.marks)
        except SearchStopped as exc:
            status = "cancelled" if isinstance(exc, SearchCancelled) else "failed"
            summary, _, detail = str(exc).partition("\n")
        except Exception as exc:
            # A failed screen grab or OCR call is no different from an unreadable screen
            status, summary, detail = "failed", f"無法讀取畫面（{type(exc).__name__}）。", ""
        if run.clicks:
            summary = "已點擊檢查但影像未核對通過，請暫停判讀並人工確認。" + summary
        safe = status == "failed" and run.clicks == 0 and (not run.touched or run.at_rest())
        return SearchOutcome(status, summary, detail, run.double_clicked, safe, run.marks)


class _Run:
    def __init__(self, desk: Desktop, read_line: LineReader, timing: Timing, cal: Calibration,
                 request: SearchRequest, superseded: Callable[[], bool], may_open: Callable[[], bool],
                 begin_opening: Callable[[], bool], ris_has_left: Callable[[], bool]) -> None:
        self.desk = desk
        self.read_line = read_line
        self.t = timing
        self.cal = cal
        self.request = request
        self.superseded = superseded
        self.may_open = may_open
        self.begin_opening = begin_opening
        self.ris_has_left = ris_has_left
        self.touched = False   # a key or click has been sent
        self.clicks = 0        # clicks on the patient row
        self.marks: dict[str, float] = {}

    @property
    def double_clicked(self) -> bool:
        return self.clicks == 2

    def mark(self, name: str) -> None:
        self.marks[name] = self.desk.now()

    # --- guards ---
    def check(self, ok: bool, message: str) -> None:
        if not ok:
            raise SearchStopped(message)

    def pause(self, seconds: float) -> None:
        end = self.desk.now() + seconds
        while True:
            if self.desk.escape_held():
                raise SearchCancelled("已按 Esc 取消，請查看目前畫面。")
            left = end - self.desk.now()
            if left <= 0:
                return
            self.desk.sleep(min(0.025, left))

    def guard(self, window: int) -> None:
        """Right before every key or click: our window in front, and nobody using the mouse."""
        if self.desk.escape_held():
            raise SearchCancelled("已按 Esc 取消，請查看目前畫面。")
        self.check(not self.desk.input_held(), "有滑鼠按鈕或修飾鍵按住，已停止。")
        self.check(window != 0 and self.desk.foreground() == window, "視窗焦點改變，已停止。")

    def give_way(self) -> None:
        if self.superseded():
            raise SearchSuperseded(_MOVED_ON)

    def securview_in_front(self) -> tuple[int, Program]:
        window = self.desk.foreground()
        program = self.desk.program_of(window)
        self.check(window != 0 and is_securview(program), "前景不是 SecurView 視窗，未搜尋。")
        return window, program

    def button_visible(self, button: Rect, sample: bytes) -> bool:
        return similar(stamp(self.desk.grab(self.cal.physical(button))), sample)

    def list_visible(self) -> bool:
        return self.button_visible(self.cal.list_button, self.cal.list_button_stamp)

    def dialog_visible(self) -> bool:
        assert self.cal.dialog_button is not None
        return self.button_visible(self.cal.dialog_button, self.cal.dialog_button_stamp)

    def at_rest(self) -> bool:
        """The patient list is in front with no dialog: the next search can start from here."""
        try:
            _, program = self.securview_in_front()
            return program.name == self.cal.list_program and self.list_visible() and not self.dialog_visible()
        except Exception:
            return False

    # --- acting ---
    def key(self, window: int, vk: int, shift: bool = False) -> None:
        self.guard(window)
        self.touched = True
        self.desk.press(vk, shift)

    def click_button(self, window: int, button: Rect, sample: bytes) -> None:
        self.guard(window)
        self.check(self.button_visible(button, sample), "按鈕外觀不符，已停止。")
        point = self.cal.physical(button).center
        process = self.desk.process_of(window)
        self.check(self.desk.process_of(self.desk.window_at(point)) == process, "按鈕被其他程式遮住，已停止。")
        self.check(self.desk.move(point), "滑鼠定位失敗，已停止。")
        self.guard(window)
        self.check(
            self.desk.cursor() == point and self.desk.process_of(self.desk.window_at(point)) == process,
            "滑鼠位置改變，已停止。",
        )
        self.touched = True
        self.desk.click()

    # --- waiting ---
    def wait_for_window(self, ready: Callable[[int, Program], bool], message: str) -> int:
        """Poll until the front SecurView window is `ready`; stop if another program stays in front."""
        deadline = self.desk.now() + self.t.window_timeout
        foreign_since: float | None = None
        while True:
            window = self.desk.foreground()
            program = self.desk.program_of(window)
            now = self.desk.now()
            if window and not is_securview(program):
                foreign_since = now if foreign_since is None else foreign_since
                self.check(now - foreign_since < self.t.foreign_window_grace, "其他程式切到前景，已停止。")
            else:
                foreign_since = None
                if window and ready(window, program) and self.desk.foreground() == window:
                    return window
            self.check(now < deadline, message)
            self.pause(self.t.poll)

    def list_ready(self, window: int, program: Program) -> bool:
        return program.name == self.cal.list_program and self.list_visible()

    def dialog_ready(self, window: int, program: Program, list_process: int) -> bool:
        """The Search dialog: the calibrated program, or a window belonging to the patient list."""
        assert self.cal.dialog_button is not None and self.cal.dialog_input is not None
        process = self.desk.process_of(window)
        belongs = (
            program.name.casefold() == self.cal.dialog_program.casefold()
            or (process == list_process and program.name == self.cal.list_program)
            or (process != list_process and self.desk.process_of(self.desk.owner_of(window)) == list_process)
        )
        return (
            process != 0
            and belongs
            and self.desk.window_at(self.cal.physical(self.cal.dialog_button).center) == window
            and self.desk.window_at(self.cal.physical(self.cal.dialog_input).center) == window
            and self.dialog_visible()
        )

    def require_dialog(self, window: int, list_process: int) -> None:
        front, program = self.securview_in_front()
        self.check(front == window and self.dialog_ready(window, program, list_process), "搜尋視窗改變，已停止。")

    # --- rows ---
    def grab_table(self) -> np.ndarray:
        return self.desk.grab(self.cal.physical(self.cal.list_rows))

    def selected_row(self, table: np.ndarray) -> Row | None:
        cells = locate_selected_row(table, self.cal)
        if not cells:
            return None
        return Row(cells, tuple(stamp(cut(table, c)) for c in cells), cut(table, cells[0]).copy())

    def selection_before_search(self, window: int) -> tuple[bytes, ...]:
        """Samples of the selected row's cells, () for a list without a selection."""
        first = self.grab_table()
        cells = locate_selected_row(first, self.cal)
        if cells:
            return tuple(stamp(cut(first, c)) for c in cells)
        if cells == []:
            self.pause(self.t.unselected_stable)
            self.guard(window)
            second = self.grab_table()
            columns = np.concatenate([_sample_columns(c, self.cal.list_rows, 48) for c in self.cal.cells])
            if locate_selected_row(second, self.cal) == [] and np.array_equal(
                first[::2, columns], second[::2, columns]
            ):
                return ()
        raise SearchStopped("搜尋前清單反白不明、多列反白或清單未穩定，未搜尋。")

    def wait_for_new_first_row(self, list_process: int, before: tuple[bytes, ...]) -> tuple[int, Row, Row]:
        """The searched patient's row, seen the same in two separate grabs."""
        deadline = self.desk.now() + self.t.result_timeout
        first: tuple[float, int, Row] | None = None
        while True:
            row, reason = None, "搜尋視窗尚未關閉或清單未在前景。"
            window = self.desk.foreground()
            if (
                window
                and self.desk.process_of(window) == list_process
                and self.desk.program_of(window).name == self.cal.list_program
                and not self.dialog_visible()
                and self.list_visible()
            ):
                row = self.selected_row(self.grab_table())
                if row is None:
                    reason = "找不到唯一反白列。"
                elif row.cells[0].y > max(2, row.cells[0].h // 3):
                    row, reason = None, "反白列不在第一列。"
                elif row.stamps == before:
                    row, reason = None, "第一列反白資料未變（可能查無此檢單）。"
                else:
                    reason = "第一列尚未穩定。"
            now = self.desk.now()
            if row is None:
                first = None
            elif first is None or first[1] != window or first[2].stamps != row.stamps or first[2].cells != row.cells:
                first = (now, window, row)
            elif now - first[0] >= self.t.row_stable:
                return window, first[2], row
            self.check(now < deadline, "等待搜尋結果逾時，未開片。" + reason)
            self.pause(self.t.poll)

    # --- the procedure ---
    def execute(self, open_images: bool) -> tuple[str, str]:
        cal = self.cal
        self.check(cal.can_open if open_images else cal.can_search, "尚未完成自動叫片校正。")
        self.check(self.desk.bounds() == cal.desktop, "螢幕配置已變更，請重新校正。")
        self.give_way()

        window, list_process, before = self.show_patient_list()
        self.give_way()
        self.search_accession(window, list_process)
        window, first, second = self.wait_for_new_first_row(list_process, before)
        self.mark("result")

        # Two readings from two separate grabs; one wrong digit in either stops here
        expected = self.request.patient_id
        readings = [self.read_line(first.pid_image), self.read_line(second.pid_image)]
        self.check(
            valid_identifier(expected) and readings == [expected, expected],
            f"第一列病歷號核對未通過，未開片。\n預期 {expected}　讀值 {readings[0] or '—'} / {readings[1] or '—'}",
        )
        if not (open_images and self.may_open()):
            return "已找到檢查，第一列病歷號相符。", f"病歷號 {expected}"
        self.open_row(window, second)
        return self.verify_images()

    def show_patient_list(self) -> tuple[int, int, tuple[bytes, ...]]:
        window, program = self.securview_in_front()
        self.check(not self.dialog_visible(), "搜尋視窗已開啟，請先關閉。")
        if not self.list_visible():
            known = program.name in (self.cal.list_program, self.cal.viewer_program)
            self.check(known or program.name.casefold() == "lightbox", "無法確認閱片視窗，請先按 G 顯示清單。")
            self.key(window, VK_G)
        window = self.wait_for_window(self.list_ready, "看不到 Local Search，請確認清單位置與校正相同。")
        self.mark("list")
        return window, self.desk.process_of(window), self.selection_before_search(window)

    def search_accession(self, window: int, list_process: int) -> None:
        cal = self.cal
        assert cal.dialog_button is not None and cal.dialog_input is not None
        self.click_button(window, cal.list_button, cal.list_button_stamp)
        window = self.wait_for_window(
            lambda w, p: self.dialog_ready(w, p, list_process), "等待搜尋視窗逾時，請確認視窗位置與校正相同。"
        )
        self.pause(self.t.dialog_settle)
        self.require_dialog(window, list_process)
        field_rect = cal.physical(cal.dialog_input)
        self.check(is_blank(self.desk.grab(field_rect)), "檢單號欄不是空白，已停止。")
        self.key(window, VK_TAB)
        self.pause(self.t.focus_settle)
        self.require_dialog(window, list_process)
        caps = self.desk.caps_lock()
        for ch in self.request.accession:
            self.key(window, VK_HYPHEN if ch == "-" else ord(ch.upper()), ch.isalpha() and ch.isupper() != caps)
            self.pause(self.t.key_gap)
        self.wait_until_typed(field_rect)
        self.require_dialog(window, list_process)
        self.click_button(window, cal.dialog_button, cal.dialog_button_stamp)
        self.mark("search")

    def wait_until_typed(self, field_rect: Rect) -> None:
        """All keys have arrived: the field has text and it stopped changing."""
        deadline = self.desk.now() + self.t.typed_timeout
        last: bytes | None = None
        since = 0.0
        while True:
            image = self.desk.grab(field_rect)
            now = self.desk.now()
            sample = image.tobytes() if has_text(image) else None
            if sample is None or sample != last:
                last, since = sample, now
            elif now - since >= self.t.typed_stable:
                return
            self.check(
                now < deadline, "檢單號欄未偵測到穩定的文字，未按 Search。請檢查英文輸入法。"
            )
            self.pause(self.t.poll)

    def open_row(self, window: int, row: Row) -> None:
        cal = self.cal
        point = row.cells[0].moved(cal.list_rows.x + cal.desktop.x, cal.list_rows.y + cal.desktop.y).center

        def on_target() -> bool:
            return self.desk.cursor() == point and self.desk.window_at(point) == window

        def require_target() -> None:
            self.guard(window)
            self.check(
                self.desk.bounds() == cal.desktop
                and self.desk.program_of(window).name == cal.list_program
                and self.list_visible(),
                "清單視窗已改變，停止點擊。",
            )
            self.guard(window)
            self.check(on_target(), "滑鼠位置改變或反白列被遮住，停止點擊。")

        if self.ris_has_left():
            raise SearchSuperseded(_LEFT_IN_RIS)
        self.mark("asked")
        self.guard(window)
        self.check(self.desk.move(point), "反白列滑鼠定位失敗，未開片。")
        deadline = self.desk.now() + self.t.pointer_timeout
        while not on_target():
            self.check(self.desk.now() < deadline, "滑鼠未到達反白列，未開片。")
            self.pause(0.005)

        now = self.selected_row(self.grab_table())
        self.check(
            now is not None and now.cells == row.cells and now.stamps == row.stamps,
            "反白位置或內容改變，未開片。",
        )
        require_target()
        if not self.may_open():
            raise SearchSuperseded("自動開啟影像已關閉，未開片。")
        if not self.begin_opening():
            raise SearchSuperseded(_MOVED_ON)
        clicked = self.desk.now()
        self.desk.click()
        self.clicks = 1
        self.pause(self.t.click_gap)
        # The first click may clear the highlight, so only the target is checked again
        require_target()
        # Not give_way(): what one click did to SecurView is for a human to look at
        self.check(
            not self.superseded() and self.may_open(), "點第一下後 RIS 換單、接收停止或自動開片關閉，未完成雙擊。"
        )
        self.check(self.desk.now() - clicked < self.desk.double_click_s(), "雙擊逾時，已停止。")
        self.desk.click()
        self.clicks = 2
        self.mark("double_click")

    def viewer_window(self) -> int:
        """The window showing images in the calibrated layout, or 0 while it is not there yet."""
        cal = self.cal
        assert cal.viewer_pid is not None and cal.viewer_date is not None
        window = self.desk.foreground()
        program = self.desk.program_of(window)
        if (
            not window
            or not is_securview(program)
            or program.name != cal.viewer_program
            or self.desk.bounds() != cal.desktop
            or self.list_visible()
        ):
            return 0
        process = self.desk.process_of(window)
        for rect in (cal.viewer_pid, cal.viewer_date):
            if self.desk.process_of(self.desk.window_at(cal.physical(rect).center)) != process:
                return 0
        return window

    def verify_images(self) -> tuple[str, str]:
        cal = self.cal
        assert cal.viewer_pid is not None and cal.viewer_date is not None
        deadline = self.desk.now() + self.t.viewer_timeout
        reason, detail = "未確認已切換到校正的影像版面。", ""
        last: tuple[int, str, str] | None = None
        while self.desk.now() < deadline:
            # Also before the first reading: the previous patient's overlay may still be drawn
            self.pause(self.t.viewer_reread)
            window = self.viewer_window()
            if not window:
                last = None
                continue
            pid = self.read_line(self.desk.grab(cal.physical(cal.viewer_pid)))
            day = self.read_line(self.desk.grab(cal.physical(cal.viewer_date)))
            self.check(self.viewer_window() == window, "影像版面改變，無法完成核對。")
            detail = (
                f"\n預期 {self.request.patient_id}　{self.request.study_date}"
                f"\n影像 {pid or '—'}　{day or '—'}"
            )
            readable = valid_identifier(pid) and parse_date(day) != ""
            reason = "未取得兩次相同讀值。" if readable else "影像上的病歷號或攝影日期無法辨識。"
            if readable and last == (window, pid, day):
                self.check(
                    pid == self.request.patient_id and parse_date(day) == self.request.study_date,
                    "影像的病歷號或攝影日期不符。" + detail,
                )
                self.mark("verified")
                return "影像病歷號與攝影日期相符。", detail.strip()
            last = (window, pid, day) if readable else None
        raise SearchStopped(reason + detail)
