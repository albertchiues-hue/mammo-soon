"""Tray menu and life cycle of automatic image retrieval on the workstation (off by default)."""

from __future__ import annotations

import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QMessageBox

from workstation.com_answers import RESULT_RETRY_S, ResultReporter
from workstation.local_search import LineReader, LocalSearch, SearchOutcome, rapidocr_line_reader
from workstation.open_guard import OpenGuard
from workstation.search_calibration import Calibration, load_calibration
from workstation.search_packet import SearchRequest
from workstation.search_receiver import ReceiverEvent, SearchControl, SearchReceiver
from workstation.serial_link import WorkstationComLink
from workstation.win_desktop import Desktop, WindowsDesktop

# Set from the tray menu, so the settings window must not write back its older copy
CONFIG_KEYS = ("auto_retrieval", "auto_open_images")
_POLL_MS = 100
# How long the right PC may take to say whether RIS still shows the order. It answers from its last reading
OPEN_CHECK_S = 0.3
# How long the end of the program may wait for the disk
_FLUSH_S = 1.0
# How long the COM port stays open at the end to tell the right PC what became of the last searches
_LAST_RESULTS_S = 1.5


def _spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="MammoStop").start()


def _spawn_last(work: Callable[[], None]) -> None:
    """Not a daemon: the program ends only after it, while its window and tray icon are gone already."""
    threading.Thread(target=work, daemon=False, name="MammoLastResults").start()


class AutoRetrieval(QObject):
    _happened = Signal(object)
    _halted = Signal(str)  # by the right PC, on the link's thread: what receiver.halt() said

    def __init__(
        self,
        *,
        config: Callable[[], dict[str, Any]],
        save: Callable[[dict[str, Any]], bool | None],
        link: WorkstationComLink,
        busy: Callable[[], bool],
        settings_open: Callable[[], bool],
        notify: Callable[[str, bool], None],
        unsent: Callable[[], bool] = lambda: False,
        make_desktop: Callable[[], Desktop] = WindowsDesktop,
        make_reader: Callable[[], LineReader] = rapidocr_line_reader,
        load: Callable[[], Calibration | None] = load_calibration,
        receiver: Callable[..., SearchReceiver] = SearchReceiver,
        guard: OpenGuard | None = None,
        spawn: Callable[[Callable[[], None]], None] = _spawn,
        spawn_last: Callable[[Callable[[], None]], None] = _spawn_last,
        parent: QObject | None = None,
    ) -> None:
        """`save` takes effect at once and returns False when it could not be written to the disk.
        `busy` is true while the report window is open, `unsent` while findings are staged in it,
        also when it is closed: the next patient must not be opened under the last one's findings.
        `notify(text, is_warning)` shows a tray notification, which Windows may keep, so it is only
        given text without patient data."""
        super().__init__(parent)
        self._config = config
        self._save = save
        self._link = link
        self._busy = busy
        self._unsent = unsent
        self._held = False  # waiting for staged findings, with the report window closed
        self._settings_open = settings_open
        self._notify = notify
        self._make_desktop = make_desktop
        self._make_reader = make_reader
        self._load = load
        self._guard = guard if guard is not None else OpenGuard()
        # Written before the right PC is told that receiving is off, removed once the settings say so too
        self._stop_note = self._guard.beside("auto-retrieval-stopped.txt")
        self._stop_open = threading.Event()  # stopped by the right PC, not in the settings yet
        # The last run could not save which searches have had their turn
        self._unsaved_note = self._guard.beside("search-order-unsaved.txt")
        self._spawn = spawn
        self._spawn_last = spawn_last
        self._calibration: Calibration | None = None
        self._desktop: Desktop | None = None
        self._read_line: LineReader | None = None
        self._dialog: Any = None
        self._alert: QMessageBox | None = None

        self._results = ResultReporter(self._link.ask, self._link.knows)
        self.receiver = receiver(self._search, self._on_receiver)
        # All on the link's threads
        self._link.on_right_clock = self.receiver.note_clock
        self._link.on_right_order = self.receiver.note_order
        self._link.retrieval_state = lambda: self.receiver.state
        self._link.answer("stop", self._stop_for_right_pc)
        self._happened.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self._halted.connect(self._stopped_by_right_pc, Qt.ConnectionType.QueuedConnection)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._results_timer = QTimer(self)
        self._results_timer.setInterval(int(RESULT_RETRY_S * 1000))
        self._results_timer.timeout.connect(self._retry_results)

        self.menu = QMenu("PACS 自動換病例號")
        self._act_status = QAction("未啟用", self.menu)
        self._act_status.setEnabled(False)
        self._act_enable = QAction("接收右機 RIS 換片", self.menu)
        self._act_enable.setCheckable(True)
        self._act_enable.triggered.connect(self.set_enabled)
        self._act_open = QAction("核對相符後自動開啟影像", self.menu)
        self._act_open.setCheckable(True)
        self._act_open.setChecked(self._opens_images())
        self._act_open.triggered.connect(self._set_open)
        act_calibrate = QAction("校正 SecurView 位置…", self.menu)
        act_calibrate.triggered.connect(self.open_calibration)
        self.menu.addAction(self._act_status)
        self.menu.addSeparator()
        self.menu.addAction(self._act_enable)
        self.menu.addAction(self._act_open)
        self.menu.addAction(act_calibrate)

    # --- on and off ---
    def restore(self) -> None:
        """At start-up: receive again if it was on when the program was last closed, unless the
        last search was not finished safely, the right PC has stopped it, or nobody knows which searches
        have had their turn."""
        was_on = self._config().get("auto_retrieval", False) is True
        stopped, unsaved = self._stop_note.armed, self._unsaved_note.armed
        if self._guard.armed:
            self._stop("已停止：上次未完成核對")
            if was_on or self._opens_images():
                # Opening too: it may have been switched off without being saved. Back to search only
                self._save({"auto_retrieval": False, "auto_open_images": False})
                self._act_open.setChecked(False)
                self._notify(
                    "上次自動換片未正常結束，接收與自動開片已關閉。請確認 SecurView 目前的病人，再重新勾選。", True
                )
        elif was_on and stopped:
            self._stop("已由右機停止")
            self._notify("右機先前已停止自動換片。要恢復時，請在這台勾選「接收右機 RIS 換片」。", True)
        elif was_on and unsaved:
            self._stop("已停止：上次的叫片順序未存檔")
            self._notify(
                "上次結束時無法儲存叫片順序，為避免已處理或已取消的叫片再次執行，接收已關閉。"
                "請確認磁碟空間與 SecurView 目前的病人，再重新勾選「接收右機 RIS 換片」。", True
            )
        elif was_on:
            self._start()
        if stopped:
            self._settle_stop()
        if unsaved and self._save_off("auto_retrieval"):
            self._unsaved_note.release()

    def set_enabled(self, on: bool) -> None:
        if on:
            self._guard.release()
            self._stop_open.clear()
            self._stop_note.release()
            self._unsaved_note.release()
            self._save({"auto_retrieval": True})
            self._start()
        else:
            self._stop("未啟用")
            self._save_off("auto_retrieval")

    def _stop_for_right_pc(self, _msg: dict[str, Any], reply: Callable[..., None]) -> None:
        """On the link's reading thread. In effect at once; the menu and the settings follow. Only the user
        here can switch it on again.

        The answer waits until a restart of the program cannot undo it, on another thread because that means
        the disk. "kept" is false when it could not be written: then it is only off for now."""
        said = self.receiver.halt()
        self._stop_open.set()

        def work() -> None:
            reply(status=said, kept=self._stop_note.hold())
            try:
                self._halted.emit(said)
            except RuntimeError:
                pass  # the program is ending; shutdown() has seen to it

        self._spawn(work)

    def _settle_stop(self) -> None:
        """The settings say that receiving is off, so the note is not needed any more."""
        if self._save_off("auto_retrieval"):
            self._stop_note.release()
        self._stop_open.clear()

    def _stopped_by_right_pc(self, said: str) -> None:
        if self.receiver.enabled:
            self._stop_note.release()
            return  # switched on again here meanwhile
        self._stop("已由右機停止")
        self._settle_stop()
        if said == "opening":
            self._notify("右機要求停止自動換片，但已開始開啟影像。請核對 SecurView 目前的病人。", True)
        elif said == "stopped":
            self._notify("右機已停止自動換片。要恢復時，請在這台勾選「接收右機 RIS 換片」。", True)

    def _save_off(self, key: str) -> bool:
        """Switched off stays off after a restart, also when the settings cannot be written. False: neither
        they nor the guard file could be."""
        return self._save({key: False}) is not False or self._guard.hold()

    def _set_open(self, on: bool) -> None:
        # A running search asks again before each click. Whatever is chosen after it began only counts
        # for the next one, so ticking this again right away does not give it back the permission
        if on:
            self.receiver.forbid_opening()
            self._save({"auto_open_images": True})
        else:
            self._save_off("auto_open_images")
            self.receiver.forbid_opening()
        if self.receiver.enabled and not self._ready():
            self._stop(self._act_status.text())

    def _opens_images(self) -> bool:
        return self._config().get("auto_open_images", False) is True

    def _ready(self) -> bool:
        """Load the calibration; say what is missing."""
        problem = ""
        try:
            self._desktop = self._desktop or self._make_desktop()
            self._calibration = self._load()
            cal = self._calibration
            missing = "SecurView 位置" if cal is None else cal.missing()
            if missing == "初始影像版面" and not self._opens_images():
                missing = ""
            if missing:
                problem = f"尚未校正{missing}"
            elif cal is not None and cal.desktop != self._desktop.bounds():
                problem = "螢幕配置已變更，請重新校正"
        except Exception as exc:
            problem = f"無法使用（{type(exc).__name__}）"
        if problem:
            self._set_status(problem)
            self._notify(f"自動叫片未啟用：{problem}。", True)
        return not problem

    def _start(self) -> None:
        if not self._ready():
            self._stop(self._act_status.text())
            return
        self.receiver.start()
        self._timer.start(_POLL_MS)
        self._listen()
        self._act_enable.setChecked(True)
        self._set_status("等待右機傳送")

    def _stop(self, status: str) -> None:
        self.receiver.stop()
        self._timer.stop()
        self._link.stop_listening()
        self._held = False
        self._act_enable.setChecked(False)
        self._set_status(status)

    def _listen(self) -> None:
        """COM is used unless reports are set to clipboard only; the clipboard is always watched."""
        cfg = self._config()
        if self.receiver.enabled and str(cfg.get("transport")) != "clipboard":
            self._link.start_listening(
                self.receiver.submit, str(cfg.get("serial_port") or "auto"), self.receiver.cancel
            )
        else:
            self._link.stop_listening()

    def config_changed(self) -> None:
        self._listen()

    def shutdown(self) -> None:
        """No search is waited for. The disk is, for a moment, while the last order is written. If the right
        PC can still be told how the last searches ended, the port is closed on another thread after that."""
        self._timer.stop()
        self._results_timer.stop()
        if self._stop_open.is_set() and not self.receiver.enabled:
            self._settle_stop()  # _stopped_by_right_pc() will not run any more
        self.receiver.stop()  # what was still waiting is reported from here, see _on_receiver()
        self._link.stop_listening()
        if self._results.telling():
            self._spawn_last(self._close_after_results)
        else:
            self._link.close()
        if not self.receiver.flush(_FLUSH_S):
            self._order_not_saved()

    def _close_after_results(self) -> None:
        try:
            self._results.wait(_LAST_RESULTS_S)
        finally:
            self._link.close()

    def _order_not_saved(self) -> None:
        """The next run would not know which searches have had their turn, so it must not receive by itself."""
        noted, done = [False], threading.Event()

        def work() -> None:
            noted[0] = self._unsaved_note.hold()
            self.receiver.log_unsaved()
            done.set()

        self._spawn(work)  # the disk may be what does not answer
        answered = done.wait(_FLUSH_S)
        if noted[0] or answered and self._save({"auto_retrieval": False}) is not False:
            then = "左機程式下次啟動時不會自動接收，請確認磁碟空間後重新勾選。"
        else:
            then = "左機程式下次啟動後可能再次執行舊的叫片，請先確認磁碟空間，啟動後立即取消勾選「接收右機 RIS 換片」。"
        self._notify("無法儲存叫片順序。" + then, True)

    # --- running ---
    def _tick(self) -> None:
        busy, unsent = self._busy(), self._unsent()
        self.receiver.set_blocked(busy or unsent)
        self._say_held(unsent and not busy)
        self.receiver.set_paused(self._dialog is not None or self._settings_open())
        self.receiver.poll_clipboard()

    def _say_held(self, held: bool) -> None:
        if held == self._held:
            return
        self._held = held
        self._set_status("暫停：暫存病灶尚未傳送" if held else "等待右機傳送")
        if held:
            self._notify("暫存病灶尚未傳送，自動換片暫停。請傳送或清空暫存病灶。", True)

    def _search(self, request: SearchRequest, control: SearchControl) -> SearchOutcome:
        """On the receiver's worker thread."""
        if not self._guard.arm():
            return SearchOutcome("failed", "無法寫入安全紀錄，未搜尋也未開片。請確認磁碟空間與資料夾權限。")
        safe = False
        try:
            outcome = self._search_guarded(request, control)
            safe = outcome.safe_to_continue
            return outcome
        finally:
            if safe:
                self._guard.disarm()
            else:
                self._guard.keep()

    def _search_guarded(self, request: SearchRequest, control: SearchControl) -> SearchOutcome:
        assert self._calibration is not None and self._desktop is not None
        if self._read_line is None:
            self._read_line = self._make_reader()
        desktop = self._desktop

        def may_open() -> bool:
            return not control.only_find and self._opens_images()

        def ris_has_left() -> bool:
            # No answer, no COM, an older right PC and "unknown" all leave it as it is without the question
            answer = self._link.ask("open", OPEN_CHECK_S, id=request.request_id)
            return answer is not None and answer.get("status") == "left"

        try:
            return LocalSearch(desktop, self._read_line).run(
                self._calibration,
                request,
                open_images=may_open(),
                superseded=control,
                may_open=may_open,
                begin_opening=control.begin_opening,
                ris_has_left=ris_has_left,
            )
        finally:
            try:
                desktop.release()
            except Exception:
                pass  # what the search found out matters more

    def _on_receiver(self, event: ReceiverEvent) -> None:
        """On any thread. The right PC is told from here, because at the end of the program the GUI thread
        does not get to _on_event() any more."""
        if event.request is not None and event.kind != "started":
            outcome = event.outcome
            if outcome is None:
                self._results.report(event.request.request_id, "expired")
            else:
                self._results.report(event.request.request_id, outcome.status, not outcome.safe_to_continue)
        self._happened.emit(event)

    def _on_event(self, event: ReceiverEvent) -> None:
        if event.request is not None and event.kind != "started":
            self._results_timer.start()  # until the right PC has heard it
        if event.kind == "started":
            self._set_status("搜尋中…")
        elif event.kind == "rejected":
            self._set_status(event.message)
            self._notify(f"未接受叫片訊息：{event.message}", True)
        elif event.kind == "dropped":
            pass  # the status is about the search that is running or has just ended
        elif event.outcome is not None:
            self._finished(event.outcome)

    def _retry_results(self) -> None:
        if not self._results.retry():
            self._results_timer.stop()

    def _finished(self, outcome: SearchOutcome) -> None:
        if not outcome.safe_to_continue:
            self._stop("已停止：" + outcome.summary)
            # Restarting the program must not start it again before someone has looked. If this
            # cannot be saved, the guard file written before the search still says so
            self._save_off("auto_retrieval")
            self._show_alert(outcome)
            return
        if not self.receiver.enabled:
            return  # switched off meanwhile; the menu already says so
        took = outcome.search_to_click_ms
        self._set_status(outcome.summary + (f"（搜尋到開片 {took} ms）" if took is not None else ""))
        if outcome.status == "failed":
            self._notify("未自動開片：" + outcome.summary, True)
        elif outcome.status == "found":
            self._notify(outcome.summary, False)

    def _show_alert(self, outcome: SearchOutcome) -> None:
        """Stays on top until acknowledged: the images on the screen may not be the RIS patient's."""
        if self._alert is not None:
            self._alert.close()
        box = QMessageBox(QMessageBox.Icon.Critical, "自動叫片已停止", outcome.summary)
        box.setInformativeText(
            (outcome.detail + "\n\n" if outcome.detail else "")
            + "請先確認 SecurView 目前的病人，再從系統匣選單重新啟用接收。"
        )
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.setModal(False)
        box.finished.connect(lambda _=0: setattr(self, "_alert", None))
        self._alert = box
        box.show()

    def _set_status(self, text: str) -> None:
        self._act_status.setText(text)

    # --- calibration ---
    def open_calibration(self) -> None:
        if self._dialog is not None:
            self._dialog.raise_()
            return
        from workstation.ui_search_calibrate import SearchCalibrationDialog

        try:
            self._desktop = self._desktop or self._make_desktop()
        except Exception as exc:
            self._notify(f"無法校正（{type(exc).__name__}）。", True)
            return
        self.receiver.set_paused(True)
        dialog = SearchCalibrationDialog(
            self._load(), self._desktop, self._make_reader, theme=str(self._config().get("theme", "dark"))
        )
        dialog.destroyed.connect(self._calibration_closed)
        self._dialog = dialog
        dialog.show()

    def _calibration_closed(self) -> None:
        self._dialog = None
        if self.receiver.enabled and not self._ready():
            self._stop(self._act_status.text())
        self.receiver.set_paused(self._settings_open())
