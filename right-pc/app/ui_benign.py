"""Phrase picker and exam-specific screening preview."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout, QComboBox, QLineEdit, QInputDialog,
)

from app.ui_theme_color import apply_color_palette, build_color_qss, repolish, density_selector
from app.report_generator import IMAGED_BREASTS, screening_report
from app.comparison_loader import ComparisonLoader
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
    def __init__(self, theme, case_label, submit, order_name=""):
        super().__init__(theme)
        self.submit = submit
        self.order_name = order_name
        self.mastectomy = ()
        self.setWindowTitle("Mammo Soon · BI-RADS 1 / 2")
        self.title.setText("乳攝報告　BI-RADS 1 / 2")
        self.resize(780, 710)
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
        self.comparison = None
        self.edit_prior = QPushButton("編輯 Comparison")
        self.edit_prior.setProperty("variant", "link")
        self.edit_prior.setAutoDefault(False)
        self.edit_prior.setEnabled(False)
        self.edit_prior.clicked.connect(self.edit_comparison)
        status.addWidget(self.edit_prior)
        layout.insertLayout(2, status)
        density_row = QHBoxLayout()
        density_row.addWidget(QLabel("乳房密度"))
        self.density = density_selector(self)
        self.density.setFixedWidth(200)
        density_row.addWidget(self.density)
        density_row.addStretch()
        layout.removeWidget(self.hint)
        density_row.addWidget(self.hint)
        layout.insertLayout(3, density_row)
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
        self.side.currentIndexChanged.connect(self.refresh_preview)
        self.extra.textChanged.connect(self.refresh_preview)
        self.copy_button.setText("確認寫入 RIS  Enter")
        self.refresh_preview()

    def apply_prior(self, result):
        self.mastectomy = result.mastectomy
        if result.imaged_side and not self.side.currentData():
            self.side.setCurrentIndex(self.side.findData(result.imaged_side))
        self.preview.setPlaceholderText("請確認本次攝影側別及良性發現。")
        self.prior_status.setText("　".join(filter(None, [result.message, result.reference])))
        self.comparison = result.block
        self.edit_prior.setEnabled(True)
        self.refresh_preview()

    def edit_comparison(self):
        text, accepted = QInputDialog.getMultiLineText(
            self, "編輯 Comparison", "Comparison", self.comparison or "")
        if accepted:
            self.comparison = text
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
