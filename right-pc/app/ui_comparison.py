"""Edit the comparison rows the physician sends: date and its own grade, newest first."""
from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from bridge.prior_comparison import NO_PRIOR_REASONS, block_from_rows, parse_row


class ComparisonDialog(QDialog):
    def __init__(self, state: str, rows, parent=None):
        super().__init__(parent)
        self.setWindowTitle("編輯比較段")
        self.resize(460, 340)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("依日期由新到舊。分級留空代表沒有分級；只影響比較段，不改本次分級。"))
        self.table = QTableWidget(0, 2, self)
        self.table.setHorizontalHeaderLabels(["日期 YYYY/MM/DD", "分級（BI-RADS category 2／外院片／空白）"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        for taken, label in rows:
            self._append(taken, label)
        buttons = QHBoxLayout()
        add = QPushButton("新增一列")
        add.clicked.connect(lambda: self._append("", ""))
        remove = QPushButton("刪除選取列")
        remove.clicked.connect(self._remove)
        buttons.addWidget(add)
        buttons.addWidget(remove)
        buttons.addStretch()
        buttons.addWidget(QLabel("無舊片時"))
        self.reason = QComboBox()
        for key, text in NO_PRIOR_REASONS.items():
            self.reason.addItem(text, key)
        index = self.reason.findData(state)
        self.reason.setCurrentIndex(index if index >= 0 else 0)
        buttons.addWidget(self.reason)
        layout.addLayout(buttons)
        self.error = QLabel("")
        layout.addWidget(self.error)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        self.state, self.rows = state, tuple(rows)

    def _append(self, taken, label):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(taken))
        self.table.setItem(row, 1, QTableWidgetItem(label))

    def _remove(self):
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)

    def values(self):
        """(state, rows) from the table, validated and sorted newest first."""
        rows = []
        for row in range(self.table.rowCount()):
            taken = (self.table.item(row, 0) or QTableWidgetItem("")).text()
            label = (self.table.item(row, 1) or QTableWidgetItem("")).text()
            if not taken.strip() and not label.strip():
                continue
            rows.append(parse_row(taken, label))
        if len({taken for taken, _ in rows}) != len(rows):
            raise ValueError("日期重複，請合併。")
        rows.sort(key=lambda item: item[0], reverse=True)
        return ("found" if rows else self.reason.currentData()), tuple(rows)

    def accept(self):
        try:
            self.state, self.rows = self.values()
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        super().accept()

    def block(self) -> str:
        return block_from_rows(self.state, self.rows)
