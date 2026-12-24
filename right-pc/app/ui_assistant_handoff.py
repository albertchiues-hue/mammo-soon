"""Standalone assistant drafting window: follows RIS row, edits priors & reference notes.

Wraps bridge.assistant_session.AssistantSession and bridge.ris_follow.Follower.
- Polls RIS once per second (one request in flight, 2 consecutive identical readings).
- Never writes to RIS while offline; never offers formal save, send or sign-off.
- Default RIS temp-save mode is manual (RIS 待人工暫存); comparison copy excludes reference fields.
- With every gate of bridge.ris_staging open, 完成備稿 also temp-saves that one case in RIS after
  the shared draft is published. A known failure may be retried by hand after a re-check;
  an unclear result never is.
"""
from __future__ import annotations

from pathlib import Path
import threading
from typing import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout,
)

from app.config import load_config
from bridge import (
    assistant_session as session_mod,
    handoff_pipeline as pipeline,
    handoff_role,
    handoff_status as status,
    prior_review as review,
    prior_sync as sync,
    ris_follow,
    ris_staging,
)
from workstation.clipboard_win import set_clipboard_text


# After copying the comparison, by what the shared receipts say about this order.
COPY_NEXT = {
    status.UNKNOWN: "但暫存結果待確認：請先回查 RIS 原單，已有內容時勿再貼上。",
    status.SAVED: "這張檢單已有暫存紀錄，勿重複貼上；備稿有更新時請人工核對差異。",
    status.FAILED: "請先回查 RIS 原單，確認尚未暫存且內容為空白後，再人工貼上暫存。",
    status.CHECK: "協作紀錄需核對：請先回查 RIS 原單，再決定是否貼上。",
    status.READING: "但醫師已開始判讀，請先與醫師確認，勿直接貼上。",
    status.SENT: "但醫師已送出報告，勿再貼上。",
    status.DONE: "但這張檢單已完成，勿再貼上。",
    status.DONE_MANUAL: "但這張檢單已完成，勿再貼上。",
}


class AssistantHandoffWindow(QDialog):
    """Independent assistant drafting window bound to AssistantSession."""

    _readingReady = Signal(object)
    _stageReady = Signal(object)

    def __init__(
        self,
        parent=None,
        *,
        shared: Callable[[], Path | None] = sync.configured_folder,
        records: Callable[[], list[review.Record]] = review.load_all,
        read_row: Callable[[], dict] | None = None,
        local: Path | None = None,
        review_folder: Path | None = None,
        clipboard_writer: Callable[[str], None] = set_clipboard_text,
        auto_poll: bool = True,
        config_getter: Callable[[], dict] = load_config,
        stage_profile: Path | None = None,
        stage_port: Callable[[ris_staging.Profile], object] = ris_staging.StagingPort,
        run_stage: Callable[[Callable[[], None]], None] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Mammo Soon · 助理備稿視窗（僅備稿，不正式存檔／簽核）")
        self.resize(820, 680)
        self._clipboard_writer = clipboard_writer
        self._updating_fields = False
        self.session = session_mod.AssistantSession(
            shared, records, local=local, review_folder=review_folder
        )
        port = pipeline.AgentPort()
        self._read_row = read_row or port.read_row
        self._readingReady.connect(self._apply_poller_callback, Qt.ConnectionType.QueuedConnection)
        self._config_getter = config_getter
        self._stage_profile = stage_profile
        self._stage_port = stage_port
        self._run_stage = run_stage or (lambda job: threading.Thread(target=job, daemon=True).start())
        self._resume_poll = False
        self._stage_idle = threading.Event()  # no temp-save is under way; set off the UI thread
        self._stage_idle.set()
        self._shut_down = False  # the program is ending: nothing new is started
        self._stageReady.connect(self._finish_stage, Qt.ConnectionType.QueuedConnection)
        self.poller = ris_follow.Follower(
            self._read_row,
            self._on_stable_reading,
            post=lambda fn: self._readingReady.emit(fn),
        )

        layout = QVBoxLayout(self)

        # Role & assistant bar
        top_row = QHBoxLayout()
        self.role_label = QLabel("")
        top_row.addWidget(self.role_label, 1)
        self.btn_set_assistant = QPushButton("設為助理端")
        self.btn_set_assistant.clicked.connect(self._set_assistant_role)
        top_row.addWidget(self.btn_set_assistant)
        top_row.addWidget(QLabel("打字員"))
        self.assistant_combo = QComboBox()
        self.assistant_combo.addItems(list(sync.ASSISTANTS))
        top_row.addWidget(self.assistant_combo)
        layout.addLayout(top_row)

        # Current case header
        self.case_label = QLabel("目前個案：尚未選取")
        self.case_label.setWordWrap(True)
        layout.addWidget(self.case_label)

        self.status_label = QLabel(self.session.message)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        # Prior table
        self.prior_table = QTableWidget(0, 4, self)
        self.prior_table.setHorizontalHeaderLabels(["舊片日期", "來源", "報告狀態", "BI-RADS"])
        self.prior_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.prior_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.prior_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.prior_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.prior_table, 1)

        # Add / remove prior controls
        prior_ctrl = QHBoxLayout()
        self.add_date_edit = QLineEdit()
        self.add_date_edit.setPlaceholderText("補登日期 YYYY/MM/DD")
        prior_ctrl.addWidget(self.add_date_edit)
        self.add_label_combo = QComboBox()
        self.add_label_combo.addItems(list(review.MANUAL))
        prior_ctrl.addWidget(self.add_label_combo)
        self.btn_add_prior = QPushButton("補登舊片")
        self.btn_add_prior.clicked.connect(self._add_prior)
        prior_ctrl.addWidget(self.btn_add_prior)
        self.btn_remove_prior = QPushButton("刪除選取")
        self.btn_remove_prior.clicked.connect(self._remove_prior)
        prior_ctrl.addWidget(self.btn_remove_prior)
        self.btn_first = QPushButton("首篩")
        self.btn_first.clicked.connect(lambda: self._set_state("first"))
        prior_ctrl.addWidget(self.btn_first)
        self.btn_none = QPushButton("無舊片")
        self.btn_none.clicked.connect(lambda: self._set_state("none"))
        prior_ctrl.addWidget(self.btn_none)
        layout.addLayout(prior_ctrl)

        # Screen-only reference inputs
        layout.addWidget(QLabel("畫面參考欄位（僅供醫師畫面參考，勿輸入個資，不寫入正式報告／ODT／剪貼簿）"))
        form = QFormLayout()
        self.ref_edits: dict[str, QLineEdit] = {}
        for key, label in (
            ("op_site", "OP site"),
            ("surgery", "手術史"),
            ("mass", "腫塊位置及大小"),
            ("note", "備註"),
        ):
            edit = QLineEdit()
            edit.setPlaceholderText(f"{label}（僅供畫面參考，勿輸入病歷號／身分證）")
            edit.editingFinished.connect(self._sync_reference_from_ui)
            self.ref_edits[key] = edit
            form.addRow(label, edit)
        layout.addLayout(form)

        # Unsaved edits & complete bar
        action_row = QHBoxLayout()
        self.btn_save_local = QPushButton("儲存本機")
        self.btn_save_local.clicked.connect(self._save_local)
        action_row.addWidget(self.btn_save_local)
        self.btn_discard = QPushButton("放棄修改")
        self.btn_discard.clicked.connect(self._discard)
        action_row.addWidget(self.btn_discard)
        self.btn_keep = QPushButton("保留我的修改")
        self.btn_keep.clicked.connect(self._keep_edits)
        action_row.addWidget(self.btn_keep)
        action_row.addStretch(1)
        self.btn_complete = QPushButton("完成備稿")
        self.btn_complete.clicked.connect(self._complete)
        action_row.addWidget(self.btn_complete)
        layout.addLayout(action_row)

        # Manual RIS temp-save bar (default until hospital probe passes)
        ris_row = QHBoxLayout()
        self.ris_mode_label = QLabel("")
        self.ris_mode_label.setWordWrap(True)
        ris_row.addWidget(self.ris_mode_label, 1)
        self.btn_copy_comp = QPushButton("複製比較段（不含參考欄）")
        self.btn_copy_comp.clicked.connect(self._copy_comparison)
        ris_row.addWidget(self.btn_copy_comp)
        self.btn_mark_saved = QPushButton("標記 RIS 已人工暫存")
        self.btn_mark_saved.clicked.connect(self._mark_manual_saved)
        ris_row.addWidget(self.btn_mark_saved)
        self.btn_retry_stage = QPushButton("核對後重試暫存")
        self.btn_retry_stage.clicked.connect(self._retry_stage)
        ris_row.addWidget(self.btn_retry_stage)
        layout.addLayout(ris_row)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self.poller.tick)
        if auto_poll:
            self._poll_timer.start()

        self.refresh_view()

    def _apply_poller_callback(self, fn) -> None:
        fn()

    def _on_stable_reading(self, reading: ris_follow.Reading) -> None:
        self.session.on_reading(reading)
        self.refresh_view()

    def _set_assistant_role(self) -> None:
        try:
            handoff_role.set_role("assistant")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "角色設定失敗", str(exc))
            return
        self.refresh_view()

    def _sync_reference_from_ui(self) -> bool:
        if self._updating_fields or self.session.work is None:
            return True
        vals = {k: e.text().strip() for k, e in self.ref_edits.items()}
        cur = self.session.work.reference
        if all(getattr(cur, k) == v for k, v in vals.items()):
            return True
        try:
            self.session.set_reference(**vals)
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return False
        self.refresh_view()
        return True

    def _add_prior(self) -> None:
        if self.session.work is None:
            return
        try:
            self.session.add_prior(self.add_date_edit.text().strip(), self.add_label_combo.currentText())
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return
        self.add_date_edit.clear()
        self.refresh_view()

    def _remove_prior(self) -> None:
        row = self.prior_table.currentRow()
        if self.session.work is None or row < 0:
            return
        rows = self.session.work.rows()
        if 0 <= row < len(rows):
            self.session.remove_prior(rows[row][0])
            self.refresh_view()

    def _set_state(self, state: str) -> None:
        if self.session.work is None:
            return
        try:
            self.session.set_state(state)
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return
        self.refresh_view()

    def _save_local(self) -> None:
        if not self._sync_reference_from_ui():
            return
        self.session.save_local()
        self.refresh_view()

    def _discard(self) -> None:
        self.session.discard()
        self.refresh_view()

    def _keep_edits(self) -> None:
        """Newer data came in next to edits: name the differences and ask before the edits win."""
        if not self._sync_reference_from_ui() or self.session.work is None:
            return
        if self.session.work.due:  # compare first; what was shown before is no longer the question
            try:
                self.session.recheck()
            except ValueError as exc:
                self.session.message = str(exc)
            self.refresh_view()
            return
        if self.session.work.newer is None:
            return
        about = self.session.work.newer
        if self._confirm("保留我的修改", f"{self.session.work.newer_why}\n以下差異將以目前修改為準"
                         "（影像側別除外，一律採用最新 PACS 證據）：\n"
                         + "\n".join(self.session.difference())
                         + "\n\n是否已核對，並確定保留目前的修改？"):
            try:
                self.session.keep_edits(about)
            except ValueError as exc:
                self.session.message = str(exc)
        self.refresh_view()

    def _complete(self) -> None:
        if not self._sync_reference_from_ui():
            return
        try:
            self.session.complete(self.assistant_combo.currentText())
        except (OSError, ValueError, sync.Conflict) as exc:
            # Not published: RIS is never touched. A conflict has its own message already.
            self.refresh_view()
            if not isinstance(exc, sync.Conflict):
                self.status_label.setText(str(exc))
            return
        self._start_stage()

    def _start_stage(self, *, retry: bool = False, expected: tuple | None = None) -> None:
        """Temp-save the published draft once, if every gate is open. Otherwise leave it manual."""
        profile, _why = ris_staging.local_gate(self._config_getter(), self._stage_profile)
        if self._shut_down or profile is None or (self.session.ris_state[0] != status.READY_MANUAL and not retry):
            self.refresh_view()
            return
        job = self.session.begin_stage(self._stage_port(profile), auto=True, retry=retry,
                                       expected=expected)
        if isinstance(job, pipeline.Outcome):
            self.session.message += job.message
            self.refresh_view()
            return
        # The agent answers one request at a time: no polling until the receipt is in.
        self._resume_poll = self._poll_timer.isActive()
        self._poll_timer.stop()
        self.refresh_view()
        self._stage_idle.clear()

        def run() -> None:
            try:
                outcome = job()  # its receipt is stored by then, or could not be
            finally:
                self._stage_idle.set()
            try:
                self._stageReady.emit(outcome)
            except RuntimeError:  # the window is gone because the program is ending
                pass

        self._run_stage(run)

    def _finish_stage(self, outcome: pipeline.Outcome) -> None:
        self.session.finish_stage(outcome)
        done = self.session.published.draft.revision if self.session.published else 0
        self.session.message = f"備稿第 {done} 版：{outcome.message}"
        self.poller.reset()
        if self._resume_poll and not self._shut_down:
            self._poll_timer.start()
        self.refresh_view()

    def shut_down(self) -> None:
        """The program is ending. Nothing new starts; a temp-save under way still gets its receipt,
        see wait_stage()."""
        self._shut_down = True
        self._poll_timer.stop()
        self.hide()

    def wait_stage(self, timeout_s: float = 0.0) -> bool:
        """Whether no RIS temp-save is under way (any more). Needs no event loop."""
        return self._stage_idle.wait(timeout_s)

    def _confirm(self, title: str, text: str) -> bool:
        """Ask about the case on screen, named in the question. RIS polling stands still meanwhile."""
        target = self.session.work.target
        text = f"病歷號 {target.pid}　檢單號 {target.acc}　攝影日 {target.exam}\n{text}"
        polling = self._poll_timer.isActive()
        self._poll_timer.stop()
        self.poller.reset()  # a reading still under way is dropped
        try:
            buttons = QMessageBox.StandardButton
            return QMessageBox.question(self, title, text, buttons.Yes | buttons.No, buttons.No) == buttons.Yes
        finally:
            if polling and not self._shut_down:
                self._poll_timer.start()

    def _retry_stage(self) -> None:
        self.session.refresh_ris_state()
        if not self.session.can_retry:
            self.refresh_view()
            return
        about = self.session.token()
        if self._confirm("單獨重試暫存", "請先在 RIS 回查這張檢單。\n"
                         "是否已確認目前尚未暫存，且內容為空白？"):
            self._start_stage(retry=True, expected=about)

    def _copy_comparison(self) -> None:
        if self.session.staging:
            return
        text = self.session.comparison_text()
        if not text:
            self.status_label.setText("尚未完成備稿，無比較段可複製。")
            return
        self.session.refresh_ris_state()  # another computer may have written meanwhile
        self.refresh_view()
        try:
            self._clipboard_writer(text)
        except Exception:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(text)
        self.status_label.setText("已複製比較段（不含參考欄），" + COPY_NEXT.get(
            self.session.ris_state[0], "請於 RIS 人工貼上暫存。"))

    def _mark_manual_saved(self) -> None:
        if self.session.published is None or self.session.work is None:
            return
        self.session.refresh_ris_state()
        about = self.session.token()
        if self.session.ris_state[0] != status.READY_MANUAL and not self._confirm(
                "標記 RIS 已人工暫存", "是否已回查 RIS 原單，確認內容正確且已暫存？"):
            return
        outcome = self.session.mark_saved(about)
        self.refresh_view()
        self.status_label.setText(outcome.message)

    def refresh_view(self) -> None:
        cur_role = handoff_role.role()
        role_text = handoff_role.ROLES.get(cur_role, "未設定（須設為助理端才能完成備稿）")
        self.role_label.setText(f"本機角色：{role_text}")
        staging = self.session.staging
        self.status_label.setText(session_mod.STAGING if staging else self.session.message)

        work = self.session.work
        self._updating_fields = True
        try:
            if work is None:
                self.case_label.setText("目前個案：尚未選取")
                self.prior_table.setRowCount(0)
                for edit in self.ref_edits.values():
                    edit.setText("")
                    edit.setEnabled(False)
            else:
                tag = f"　【{session_mod.UNQUERIED}】" if work.unqueried else ""
                pending_tag = "　【RIS 已換單，請先儲存本機或放棄修改】" if self.session.pending else ""
                self.case_label.setText(
                    f"病歷號 {work.target.pid}　｜　檢單號 {work.target.acc}　｜　攝影日 {work.target.exam}{tag}{pending_tag}"
                )
                rows = work.rows()
                self.prior_table.setRowCount(len(rows))
                for r, vals in enumerate(rows):
                    for c, val in enumerate(vals):
                        self.prior_table.setItem(r, c, QTableWidgetItem(val))
                for key, edit in self.ref_edits.items():
                    edit.setEnabled(not staging)
                    edit.setText(getattr(work.reference, key))
        finally:
            self._updating_fields = False

        has_work = work is not None and not staging
        for btn in (self.btn_add_prior, self.btn_remove_prior, self.btn_first, self.btn_none,
                    self.btn_save_local, self.btn_discard):
            btn.setEnabled(has_work)
        owed = work is not None and work.due is not None
        self.btn_keep.setVisible(owed or (work is not None and work.newer is not None))
        self.btn_keep.setText("重新核對" if owed else "保留我的修改")
        self.btn_keep.setEnabled(has_work and not self.session.pending)
        self.btn_complete.setEnabled(not self.session.blocked())
        has_pub = self.session.published is not None
        self.btn_copy_comp.setEnabled(has_pub and not staging)
        self.btn_mark_saved.setEnabled(has_pub and not staging)
        self.btn_retry_stage.setEnabled(self.session.can_retry and not staging and self.session.matches_published())
        self.ris_mode_label.setText("RIS 暫存狀態：" + self._ris_text())

    def _ris_text(self) -> str:
        profile, why = ris_staging.local_gate(self._config_getter(), self._stage_profile)
        self.btn_retry_stage.setVisible(profile is not None)
        published = self.session.published
        if published is None:
            return (f"RIS 待人工暫存（{why}，不自動寫入 RIS）" if profile is None
                    else "完成備稿後自動暫存這一筆")
        if self.session.staging:
            return f"第 {published.draft.revision} 版暫存中"
        state, note = self.session.ris_state
        if state == status.READY_MANUAL:
            return f"已備妥第 {published.draft.revision} 版／RIS 待人工暫存" + (f"（{note or why}）" if note or why else "")
        return f"第 {published.draft.revision} 版　{state}" + (f"（{note}）" if note else "")

    def closeEvent(self, event) -> None:
        if self.session.staging and not self._shut_down:  # ending the program waits by itself
            event.ignore()  # closing now would lose the receipt
            return
        self._poll_timer.stop()
        super().closeEvent(event)
