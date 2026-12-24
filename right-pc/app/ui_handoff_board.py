"""Physician-side collaboration board: 5-second background polling, counts and filters.

Shows 待備稿、已備妥待判讀、判讀中、已完成、需處理 counts, defaults to 可判讀,
with 全部 and 未完成 filters. Optional local-only RIS export (.xls) lookup maps
hashed case keys to local accession numbers without ever guessing identity.
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import threading
import time
from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout,
)

from app import handoff_progress
from bridge import handoff_role, handoff_status as status, handoff_store, prior_sync as sync

# The shared folder's clock is read this often; in between this PC's monotonic clock goes on from it
CLOCK_EVERY_S = 600.0
FILTERS = ("可判讀", "未完成", "全部")


def load_local_worklist_map(xls_path: Path) -> dict[str, tuple[str, str]]:
    """Map hashed case key -> (pid, acc) from a local RIS export XLS. Never guesses."""
    from bridge import worklist_preview as preview

    rules, _notice = preview.load_rules()
    pv = preview.read_preview(xls_path, rules)
    mapping: dict[str, tuple[str, str]] = {}
    for row in (entry.row for entry in pv.entries):
        if row is None:  # an incomplete or contradicting line
            continue
        try:
            case = sync.Case.identify(row.pid, row.acc, row.exam)
        except ValueError:
            continue
        mapping[case.key] = (row.pid, row.acc)
    return mapping


class HandoffBoardPoller(QObject):
    """Polls the shared folder every 5 seconds off the UI thread."""

    updated = Signal(object, str, str)   # (Board | None, last_ok_hhmmss, error_msg)
    notify = Signal(str)                 # count-only tray notification (no identifiers)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        folder_getter: Callable[[], Path | None] = sync.configured_folder,
        day_getter: Callable[[], str] | None = None,
        interval_ms: int = 5000,
    ):
        super().__init__(parent)
        self._folder_getter = folder_getter
        self._day_getter = day_getter  # None: today, see handoff_store.shared_day()
        self._clock: tuple[Path, handoff_store.Clock | None, float] | None = None  # folder, its clock, when read
        self._busy = False
        self._previous_ready: frozenset[str] | None = None
        self.last_board: status.Board | None = None
        self.last_ok_time: str = ""
        self.last_error: str = ""
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self.poll_once)

    def start(self) -> None:
        self.poll_once()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def poll_once(self) -> bool:
        if self._busy:
            return False
        self._busy = True
        day = self._day_getter() if self._day_getter else ""

        def job():
            board_obj = None
            err = ""
            ok_time = ""
            try:
                folder = self._folder_getter()
                if not folder:
                    err = "未設定共用資料夾"
                else:
                    board_obj = status.board(folder, day or self._today(folder))
                    ok_time = datetime.now().strftime("%H:%M:%S")
            except (OSError, ValueError) as exc:
                err = f"斷線或資料異常，資料可能過期（{exc}）"
            try:
                self._deliver_from_worker(board_obj, ok_time, err)
            except RuntimeError:
                pass

        threading.Thread(target=job, daemon=True).start()
        return True

    def _today(self, folder: Path) -> str:
        """On the polling thread, of which there is only one at a time."""
        now = time.monotonic()
        if self._clock is None or self._clock[0] != folder or now - self._clock[2] > CLOCK_EVERY_S:
            self._clock = (folder, handoff_store.read_clock(folder), now)
        return handoff_store.shared_day(self._clock[1])

    def _deliver_from_worker(self, board_obj, ok_time: str, err: str) -> None:
        self._busy = False
        if board_obj is not None:
            self.last_board = board_obj
            self.last_ok_time = ok_time
            self.last_error = ""
            current_ready = board_obj.ready_keys()
            note = status.notification(self._previous_ready, current_ready)
            self._previous_ready = current_ready
            self.updated.emit(board_obj, ok_time, "")
            if note:
                self.notify.emit(note)
        else:
            self.last_error = err
            self.updated.emit(self.last_board, self.last_ok_time, err)


class HandoffBoardDialog(QDialog):
    """Resident physician/assistant collaboration board."""

    def __init__(
        self,
        parent=None,
        *,
        folder_getter: Callable[[], Path | None] = sync.configured_folder,
        poller: HandoffBoardPoller | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Mammo Soon · 助理備稿與醫師判讀協作清單")
        self.resize(840, 560)
        self._folder_getter = folder_getter
        self._local_map: dict[str, tuple[str, str]] = {}
        self._current_filter = "可判讀"
        self._board: status.Board | None = None
        self._visible_cases: list[status.CaseState] = []

        layout = QVBoxLayout(self)

        # Role bar
        role_row = QHBoxLayout()
        self.role_label = QLabel("")
        role_row.addWidget(self.role_label, 1)
        self.btn_role_doctor = QPushButton("設為醫師端")
        self.btn_role_doctor.clicked.connect(lambda: self._set_role("doctor"))
        self.btn_role_assistant = QPushButton("設為助理端")
        self.btn_role_assistant.clicked.connect(lambda: self._set_role("assistant"))
        role_row.addWidget(self.btn_role_doctor)
        role_row.addWidget(self.btn_role_assistant)
        layout.addLayout(role_row)

        # Controls bar
        ctrl_row = QHBoxLayout()
        ctrl_row.addWidget(QLabel("匯入日期"))
        shown = poller.last_board if poller is not None else None
        self.day_edit = QLineEdit(shown.day if shown is not None else date.today().isoformat())
        self.day_edit.setFixedWidth(120)
        ctrl_row.addWidget(self.day_edit)
        self.refresh_btn = QPushButton("立即更新")
        self.refresh_btn.clicked.connect(self.refresh_now)
        ctrl_row.addWidget(self.refresh_btn)
        self.load_xls_btn = QPushButton("載入本機 RIS 名單對照 (.xls)…")
        self.load_xls_btn.clicked.connect(self._choose_local_xls)
        ctrl_row.addWidget(self.load_xls_btn)
        ctrl_row.addStretch(1)
        self.sync_label = QLabel("尚未更新")
        ctrl_row.addWidget(self.sync_label)
        layout.addLayout(ctrl_row)

        # 5-bucket summary bar
        self.summary_label = QLabel(status.summary({}))
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        # Filter bar
        filter_row = QHBoxLayout()
        self._filter_group = QButtonGroup(self)
        self._filter_buttons: dict[str, QPushButton] = {}
        for name in FILTERS:
            btn = QPushButton(name)
            btn.setCheckable(True)
            btn.setChecked(name == self._current_filter)
            btn.clicked.connect(lambda _chk=False, n=name: self.set_filter(n))
            self._filter_group.addButton(btn)
            self._filter_buttons[name] = btn
            filter_row.addWidget(btn)
        filter_row.addStretch(1)
        self.manual_done_btn = QPushButton("人工確認完成")
        self.manual_done_btn.setEnabled(False)
        self.manual_done_btn.clicked.connect(self.mark_selected_done_manual)
        filter_row.addWidget(self.manual_done_btn)
        layout.addLayout(filter_row)

        # Cases table
        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(["序號", "檢查日", "批次", "狀態", "本機對照檢單號", "說明"])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._update_action_buttons)
        layout.addWidget(self.table, 1)

        self._owns_poller = poller is None
        self._poller = poller or HandoffBoardPoller(
            self, folder_getter=folder_getter, day_getter=self.selected_day
        )
        self._poller.updated.connect(self.apply_update, Qt.ConnectionType.QueuedConnection)
        self._refresh_role_label()
        if self._poller.last_board is not None or self._poller.last_error:
            self.apply_update(self._poller.last_board, self._poller.last_ok_time, self._poller.last_error)

    def selected_day(self) -> str:
        return self.day_edit.text().strip() or date.today().isoformat()

    def _refresh_role_label(self) -> None:
        cur = handoff_role.role()
        text = handoff_role.ROLES.get(cur, "未設定（請先明確指定本機為醫師端或助理端）")
        self.role_label.setText(f"本機角色：{text}")
        self._update_action_buttons()

    def _set_role(self, value: str) -> None:
        try:
            handoff_role.set_role(value)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "角色設定失敗", str(exc))
            return
        self._refresh_role_label()

    def set_local_map(self, mapping: dict[str, tuple[str, str]]) -> None:
        self._local_map = dict(mapping)
        self._render_rows()

    def _choose_local_xls(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "選取本機 RIS 匯出名單（僅供本機對照檢單號）", "", "Excel 97-2003 (*.xls)"
        )
        if not chosen:
            return
        try:
            self.set_local_map(load_local_worklist_map(Path(chosen)))
        except Exception as exc:
            QMessageBox.warning(self, "無法讀取名單", str(exc))

    def set_filter(self, name: str) -> None:
        if name not in FILTERS:
            return
        self._current_filter = name
        if name in self._filter_buttons:
            self._filter_buttons[name].setChecked(True)
        self._render_rows()

    def refresh_now(self) -> None:
        day = self.selected_day()
        try:
            folder = self._folder_getter()
            if not folder:
                self.apply_update(self._board, self._poller.last_ok_time, "未設定共用資料夾")
                return
            b = status.board(folder, day)
            self.apply_update(b, datetime.now().strftime("%H:%M:%S"), "")
        except (OSError, ValueError) as exc:
            self.apply_update(self._board, self._poller.last_ok_time, f"斷線或資料異常，資料可能過期（{exc}）")

    def apply_update(self, board_obj: status.Board | None, ok_time: str, err: str) -> None:
        if board_obj is not None:
            self._board = board_obj
        if err:
            stamp = f"最後成功 {ok_time}｜" if ok_time else ""
            self.sync_label.setText(f"{stamp}斷線：資料可能過期（{err}）")
        elif self._board is None:
            self.sync_label.setText("尚未匯入名單")
        elif not self._board.imported:
            self.sync_label.setText(f"最後更新 {ok_time}｜尚未匯入名單")
        else:
            self.sync_label.setText(f"最後更新 {ok_time}")

        if self._board is None or not self._board.imported:
            self.summary_label.setText("尚未匯入名單　｜　" + status.summary({}))
            self._visible_cases = []
            self.table.setRowCount(0)
            self._update_action_buttons()
            return

        self.summary_label.setText(status.summary(self._board.counts()))
        self._render_rows()

    def _render_rows(self) -> None:
        if self._board is None or not self._board.imported:
            self._visible_cases = []
            self.table.setRowCount(0)
            self._update_action_buttons()
            return
        self._visible_cases = self._board.view(self._current_filter)
        self.table.setRowCount(len(self._visible_cases))
        for r, case in enumerate(self._visible_cases):
            local_pair = self._local_map.get(case.key) or self._local_map.get(case.list_key)
            local_acc = local_pair[1] if local_pair else ""
            vals = (str(case.seq), case.exam, str(case.batch), case.state, local_acc, case.note)
            for c, val in enumerate(vals):
                self.table.setItem(r, c, QTableWidgetItem(val))
        self._update_action_buttons()

    def _selected_case(self) -> status.CaseState | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._visible_cases):
            return self._visible_cases[row]
        return None

    def _update_action_buttons(self) -> None:
        case = self._selected_case()
        can_mark = (
            handoff_role.role() == "doctor"
            and case is not None
            and case.draft_revision > 0
            and not case.terminal
        )
        self.manual_done_btn.setEnabled(can_mark)

    def mark_selected_done_manual(self) -> bool:
        case = self._selected_case()
        if case is None or case.draft_revision <= 0 or case.terminal:
            return False
        folder = self._folder_getter()
        if not folder:
            return False
        try:
            res = handoff_progress.record(
                sync.Case(case.key, case.exam),
                case.draft_revision,
                "done_manual",
                folder=folder,
            )
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "無法標記完成", str(exc))
            return False
        if res is None:
            return False
        self.refresh_now()
        return True
