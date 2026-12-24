"""Phrase picker and exam-specific screening preview."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout, QComboBox, QLineEdit,
)

from app.ui_theme_color import apply_color_palette, build_color_qss, repolish, density_selector
from app.report_generator import IMAGED_BREASTS, screening_report
from app.comparison_loader import ComparisonLoader
from app import handoff_progress
from app.ui_comparison import ComparisonDialog
from bridge import prior_comparison
from workstation.clipboard_win import set_clipboard_text


SIDES = (("右 Rt", "R"), ("左 Lt", "L"), ("雙側", "B"))
PHRASES = (
    ("Postoperative change",
     "Tissue loss, architectural distortion in the {site}, compatible with postoperative change."),
    ("Diffuse punctate microcalcification",
     "Diffuse punctate microcalcification in the {site}, benign finding is considered."),
    ("Coarse calcification",
     "Coarse calcification in the {site}, benign finding is considered."),
)


class BenignDialog(QDialog):
    def __init__(self, theme="light", writer=set_clipboard_text):
        super().__init__()
        self.writer = writer
        self.setWindowTitle("Mammo Soon · Benign findings")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(490)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        title = self.title = QLabel("良性發現", self)
        title.setObjectName("HeaderTitle")
        layout.addWidget(title)
        self.hint = QLabel("每項點選側別，再點一次取消。可同時選多項。")
        layout.addWidget(self.hint)
        grid = QGridLayout()
        layout.addLayout(grid)
        self.rows = []
        for row, (label, _) in enumerate(PHRASES):
            grid.addWidget(QLabel(label), row, 0)
            buttons = []
            self.rows.append(buttons)
            for col, (side, _) in enumerate(SIDES):
                button = QPushButton(side, self)
                button.setProperty("role", "chip")
                button.setCheckable(True)
                button.setAutoDefault(False)
                button.clicked.connect(lambda _, r=row, c=col: self.select_side(r, c))
                grid.addWidget(button, row, col + 1)
                buttons.append(button)
        self.preview = QPlainTextEdit(self)
        self.preview.setObjectName("ReportBox")
        self.preview.setReadOnly(True)
        self.preview.setPlaceholderText("英文片語預覽")
        self.preview.setFixedHeight(135)
        layout.addWidget(self.preview)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.note = QLabel("僅複製片語，不送出報告")
        actions.addWidget(self.note)
        actions.addStretch()
        cancel = QPushButton("取消  Esc", self)
        cancel.setAutoDefault(False)
        cancel.setProperty("variant", "secondary")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.copy_button = QPushButton("複製  Enter", self)
        self.copy_button.setProperty("variant", "primary")
        self.copy_button.setDefault(True)
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_phrases)
        actions.addWidget(self.copy_button)
        apply_color_palette(self, theme)
        self.setStyleSheet(build_color_qss(theme))

    def select_side(self, row, col):
        for index, button in enumerate(self.rows[row]):
            if index != col:
                button.setChecked(False)
            button.setProperty("selected", "true" if button.isChecked() else "false")
            repolish(button)
        self.refresh_preview()

    def phrases(self):
        return [
            "> " + phrase.format(site=IMAGED_BREASTS[code])
            for (_, phrase), buttons in zip(PHRASES, self.rows)
            for (_, code), button in zip(SIDES, buttons)
            if button.isChecked()
        ]

    def refresh_preview(self):
        lines = self.phrases()
        self.preview.setPlainText("\n".join(lines))
        self.copy_button.setEnabled(bool(lines))

    def copy_phrases(self):
        text = self.preview.toPlainText()
        if not text:
            return
        try:
            self.writer(text)
        except (OSError, MemoryError, RuntimeError):
            QMessageBox.warning(self, "複製失敗", "無法寫入剪貼簿，請再試一次。")
            return
        self.accept()


class ScreeningDialog(BenignDialog):
    def __init__(self, theme, case_label, submit, order_name="", exam_date=""):
        super().__init__(theme)
        self.submit = submit
        self.order_name = order_name
        self.exam_date = exam_date
        self.mastectomy = ()
        self.comparison = None
        self.comparison_state = "none"
        self.comparison_rows = ()
        self.comparison_edited = False
        self.applied_prior = None
        self.current_prior_case = None
        self._handoff_recorder = handoff_progress.Recorder()
        self.setWindowTitle("Mammo Soon · BI-RADS 1 / 2")
        self.title.setText("乳攝報告　BI-RADS 1 / 2")
        self.resize(780, 740)
        layout = self.layout()
        header = QHBoxLayout()
        case = QVBoxLayout()
        case.addWidget(QLabel(case_label))
        self.order_label = QLabel(f"醫囑名稱　{order_name.strip() or '未取得'}")
        self.order_label.setWordWrap(True)
        case.addWidget(self.order_label)
        header.addLayout(case, 1)
        self.side = QComboBox()
        for label, code in (("請選本次攝影側別", ""), ("雙側攝影", "B"), ("右側攝影", "R"), ("左側攝影", "L")):
            self.side.addItem(label, code)
        header.addWidget(self.side)
        layout.insertLayout(1, header)
        status = QHBoxLayout()
        self.prior_status = QLabel("正在讀取助理備稿…")
        self.prior_status.setWordWrap(True)
        status.addWidget(self.prior_status, 1)
        self.edit_prior = QPushButton("編輯比較段")
        self.edit_prior.setProperty("variant", "link")
        self.edit_prior.setAutoDefault(False)
        self.edit_prior.setEnabled(False)
        self.edit_prior.clicked.connect(self.edit_comparison)
        status.addWidget(self.edit_prior)
        layout.insertLayout(2, status)
        self.prior_reference = QLabel("")
        self.prior_reference.setWordWrap(True)
        self.prior_reference.hide()
        layout.insertWidget(3, self.prior_reference)
        # What the workstation says about findings that have not been sent. It never keeps anyone from writing
        self.left_status = QLabel("正在確認左機有無未送出的病灶…")
        self.left_status.setWordWrap(True)
        layout.insertWidget(layout.count() - 1, self.left_status)  # above the buttons
        density_row = QHBoxLayout()
        density_row.addWidget(QLabel("乳房密度"))
        self.density = density_selector(self)
        self.density.setFixedWidth(200)
        density_row.addWidget(self.density)
        density_row.addStretch()
        layout.removeWidget(self.hint)
        density_row.addWidget(self.hint)
        layout.insertLayout(4, density_row)
        self.loader = ComparisonLoader(self, self.apply_prior)
        self.finished.connect(self.loader.cancel)
        self.extra = QLineEdit()
        self.extra.setPlaceholderText("其他良性 finding（英文，可留空）")
        layout.insertWidget(layout.indexOf(self.preview), self.extra)
        self.preview.setMinimumHeight(155)
        self.preview.setMaximumHeight(16777215)
        layout.setStretch(layout.indexOf(self.preview), 1)
        self.density.changed.connect(self.refresh_preview)
        self.preview.setPlaceholderText("正在讀取助理備稿與攝影側別…")
        self.prior_clash = ""  # the order has a second exam day: nothing is written into RIS
        self.side_automatic = False  # filled in from the draft, not chosen by the physician
        self.side.currentIndexChanged.connect(self._side_chosen)
        self.extra.textChanged.connect(self.refresh_preview)
        self.copy_button.setText("確認寫入 RIS  Enter")
        self.refresh_preview()

    def show_left(self, text, warning):
        """`warning`: there may be findings on the workstation for this report."""
        self.left_status.setText(("⚠ " if warning else "") + text)
        self.left_status.setStyleSheet("color: #DC2626; font-weight: 600;" if warning else "")

    def _confirm_apply_prior(self, result) -> bool:
        reply = QMessageBox.question(
            self,
            "套用助理備稿比較段",
            f"偵測到助理備稿更新或已有醫師編輯內容：\n{result.message}\n\n是否套用新版比較段？（不影響本次良性項目與分級）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _side_chosen(self):
        self.side_automatic = False
        self.refresh_preview()

    def _settle_side(self, result, declined):
        """Take over, change or clear the side by the newest evidence. Returns what to tell the physician."""
        side, automatic, note = prior_comparison.settle_side(
            self.side.currentData(), self.side_automatic, result, declined=declined)
        self.side.setCurrentIndex(self.side.findData(side))
        self.side_automatic = automatic
        return note

    def _mark_reading(self, result, used):
        """Record the case under the draft version that is really in the report, 0 for none."""
        if result.ready and result.case_key and self.exam_date:
            revision = used[1] if used and used[0] == result.case_key else 0
            self.current_prior_case = (result.case_key, self.exam_date, revision)
            self._handoff_recorder.mark(*self.current_prior_case, "reading")

    def apply_prior(self, result):
        self.preview.setPlaceholderText("請確認本次攝影側別及良性發現。")
        self.edit_prior.setEnabled(True)
        self.prior_clash = result.message if result.exam_conflict else ""
        # Reference info (OP site / surgery / mass / note) stays strictly on-screen.
        ref_line = f"畫面參考（不寫入報告）：{result.reference}" if result.reference else ""
        if ref_line:
            self.prior_reference.setText(ref_line)
            self.prior_reference.show()
        else:
            self.prior_reference.setText("")
            self.prior_reference.hide()
        # Applying the draft replaces only the comparison paragraph; benign phrases and the
        # extra line are kept. Ask only when the physician already edited the comparison,
        # otherwise a declined first prompt would leave no preview and block sending.
        action = prior_comparison.decide(self.applied_prior, result, doctor_text=self.comparison_edited)
        self._mark_reading(result, result.token if action == "apply" else self.applied_prior)
        # The side is looked at for every reply, see prior_comparison.settle_side.
        declined = action == "ask" and not self._confirm_apply_prior(result)
        doubt = prior_comparison.unsupported(self.applied_prior, result)
        side_note = self._settle_side(result, declined)
        self.prior_status.setText("　".join(filter(None, [
            "保留現有內容，請確認比較段" if declined else result.message, doubt, side_note, ref_line])))
        if action == "skip" or declined:
            return
        self.mastectomy = result.mastectomy
        self.comparison = result.block
        self.comparison_state = result.state
        self.comparison_rows = tuple(result.rows)
        self.applied_prior = result.token
        self._mark_reading(result, result.token)
        self.refresh_preview()

    def edit_comparison(self):
        dlg = ComparisonDialog(self.comparison_state, self.comparison_rows, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.comparison_state = dlg.state
            self.comparison_rows = dlg.rows
            self.comparison = dlg.block()
            self.comparison_edited = True
            self.refresh_preview()

    def refresh_preview(self):
        side = self.side.currentData()
        conflict = False
        for buttons in self.rows:
            for (_, code), button in zip(SIDES, buttons):
                allowed = side in ("B", code)
                conflict |= button.isChecked() and not allowed
                button.setEnabled(allowed or button.isChecked())
        lines = self.phrases()
        extra = self.extra.text().strip().lstrip("> ")
        if extra:
            lines.append("> " + extra)
        text = "" if conflict or self.comparison is None else screening_report(
            side, "\n".join(lines), self.comparison, order_name=self.order_name,
            density=self.density.current(), mastectomy=self.mastectomy)
        category = "BI-RADS 2" if lines else "BI-RADS 1"
        self.note.setText("請取消與攝影側別不符的選項" if conflict else
                          f"{category}　請確認本次沒有左機病灶" if side else
                          "讀取中…" if self.comparison is None else "請確認本次攝影側別")
        self.preview.setPlainText(text)
        self.copy_button.setEnabled(bool(text))

    def copy_phrases(self):
        text = self.preview.toPlainText()
        if text and self.submit(text):
            self.accept()
