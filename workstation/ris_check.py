"""Compares the patient in the report window with the one open in RIS, and fetches the assistant's draft for it.

Both only inform: sending is checked again by the right PC, and nothing of the draft goes into a field. What is
shown belongs to one chart number and study date and is gone as soon as either changes.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, NamedTuple

from PySide6.QtCore import QObject, Qt, QTimer, Signal

# The right PC reads RIS for the first, and the shared folder for the second
CASE_ANSWER_S = 5.0
DRAFT_ANSWER_S = 8.0
_MAX_PARTS = 16
_TYPING_MS = 500


class RisView(NamedTuple):
    problem: str = ""  # RIS shows another patient or day
    draft: str = ""
    mastectomy: tuple[str, ...] = ()  # "R", "L"

    def side_problem(self, side: str | None) -> str:
        """`side` as chosen for a finding: "Rt" or "Lt"."""
        code = {"Rt": "R", "Lt": "L"}.get(side or "", "")
        if not code or code not in self.mastectomy:
            return ""
        return f"助理備稿記載{'右' if code == 'R' else '左'}側全乳切除，與目前選擇的側別相同，請確認。"


def describe_case(answer: dict[str, Any] | None, pid: str, date: str) -> str:
    """A warning for the user. Only an express "mismatch" is one: a missing answer says nothing."""
    if answer is None or answer.get("status") != "mismatch":
        return ""
    if answer.get("samePid") is False:
        return f"右機 RIS 目前是病歷號 {answer.get('pid') or '（空白）'}，與這裡的 {pid} 不同。請先確認病人。"
    return f"右機 RIS 的檢查日期是 {answer.get('date') or '（空白）'}，與這裡的 {date} 不同。請先確認檢查。"


class RisCheck(QObject):
    changed = Signal(object)  # RisView
    _answered = Signal(int, object)

    def __init__(self, ask: Callable[..., dict[str, Any] | None], knows: Callable[[str], bool] = lambda _what: True,
                 parent: QObject | None = None) -> None:
        """`ask` and `knows` are WorkstationComLink's; the first is called on another thread."""
        super().__init__(parent)
        self._ask = ask
        self._knows = knows
        self._asked = 0  # answers to an earlier question are dropped
        self._case = ("", "")
        self.view = RisView()
        self._answered.connect(self._show, Qt.ConnectionType.QueuedConnection)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._start)

    def clear(self) -> None:
        self._asked += 1
        self._timer.stop()
        self._case = ("", "")
        self._set(RisView())

    def look(self, pid: str, date: str, *, typing: bool = False) -> None:
        """The report window shows this patient now. What it showed about another one goes at once."""
        case = pid.strip(), date.strip()
        if case == self._case:
            return
        self.clear()
        self._case = case
        if case[0]:
            self._timer.start(_TYPING_MS if typing else 0)

    def _start(self) -> None:
        if not self._knows("case"):
            return
        threading.Thread(
            target=self._work, args=(self._asked, *self._case), daemon=True, name="MammoRisCheck"
        ).start()

    def _work(self, number: int, pid: str, date: str) -> None:
        try:
            answer = self._ask("case", CASE_ANSWER_S, pid=pid, date=date)
            view = RisView(describe_case(answer, pid, date))
            self._answered.emit(number, view)
            if date and answer is not None and answer.get("status") == "match" and number == self._asked:
                self._answered.emit(number, self._read_draft(pid, date))
        except RuntimeError:
            pass  # the window is gone

    def _read_draft(self, pid: str, date: str) -> RisView:
        """In parts, so that heartbeats and searches get through in between."""
        text, mastectomy, token, part = "", (), None, 0
        while True:
            answer = self._ask("draft", DRAFT_ANSWER_S, pid=pid, date=date, part=part)
            if (
                answer is None or answer.get("status") != "ok"
                or (answer.get("pid"), answer.get("date")) != (pid, date)
                or part and answer.get("token") != token
            ):
                return RisView()
            token, parts = answer.get("token"), answer.get("parts")
            text += str(answer.get("text") or "")
            sides = answer.get("mastectomy")
            mastectomy = tuple(s for s in sides if s in ("R", "L")) if isinstance(sides, list) else ()
            part += 1
            if type(parts) is not int or parts > _MAX_PARTS:
                return RisView()
            if part >= parts:
                return RisView("", text, mastectomy)

    def _show(self, number: int, view: RisView) -> None:
        if number == self._asked:
            self._set(view)

    def _set(self, view: RisView) -> None:
        if view != self.view:
            self.view = view
            self.changed.emit(view)
