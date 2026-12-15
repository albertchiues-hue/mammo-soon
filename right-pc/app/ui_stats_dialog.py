"""Screening report statistics dialog (unique patient deduplication + date range query)."""

from __future__ import annotations

from datetime import date, timedelta

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.stats_store import StatsStore
from app.ui_theme_color import (
    ColorSegmentedControl,
    ColorTextField,
    FlowLayout,
    apply_color_palette,
    build_color_qss,
)


class StatsDialog(QDialog):
    """Query unique saved patients, positive/abnormal counts, and positive rate over any date range."""

    def __init__(
        self,
        stats_store: StatsStore,
        *,
        theme_name: str = "light",
        scale_mult: float = 1.0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = stats_store
        self._theme = theme_name
        self._scale_mult = scale_mult

        self.setWindowTitle("篩檢報告統計查詢（依病歷號去重）")
        self.resize(680, 540)
        self.setMinimumSize(520, 420)

        self._build_ui()
        apply_color_palette(self, self._theme)
        self.setStyleSheet(build_color_qss(self._theme, self._scale_mult))
        self._apply_preset("month")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        hdr = QLabel("篩檢報告人數統計", self)
        hdr.setObjectName("HeaderTitle")
        root.addWidget(hdr)

        sub = QLabel(
            "同一位病人（依病歷號正規化去重）若有多個病灶或重複修改存檔，僅計為 1 人；未來納入陰性個案後可直接呈現陽性率。",
            self,
        )
        sub.setObjectName("SectionHint")
        sub.setWordWrap(True)
        root.addWidget(sub)

        # Presets + date basis
        ctrl_card = QFrame(self)
        ctrl_card.setObjectName("SectionCard")
        ctrl_lay = QVBoxLayout(ctrl_card)
        ctrl_lay.setContentsMargins(12, 12, 12, 12)
        ctrl_lay.setSpacing(10)

        preset_row = QWidget(ctrl_card)
        preset_flow = FlowLayout(preset_row, margin=0, h_spacing=6, v_spacing=6)
        for key, label in (
            ("today", "今日"),
            ("week", "近 7 天"),
            ("month", "本月"),
            ("prev_month", "上月"),
            ("year", "今年"),
        ):
            btn = QPushButton(label, preset_row)
            btn.setProperty("variant", "secondary")
            btn.setProperty("size", "sm")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _chk=False, k=key: self._apply_preset(k))
            preset_flow.addWidget(btn)

        self._basis_seg = ColorSegmentedControl(
            [("save_date", "依儲存日期"), ("exam_date", "依攝影日期")],
            compact=True,
            parent=preset_row,
        )
        self._basis_seg.changed.connect(lambda _v: self.refresh_query())
        preset_flow.addWidget(self._basis_seg)
        ctrl_lay.addWidget(preset_row)

        range_row = QHBoxLayout()
        range_row.setSpacing(10)
        self._start_field = ColorTextField("起始日期", placeholder="YYYY-MM-DD", parent=ctrl_card)
        self._end_field = ColorTextField("結束日期", placeholder="YYYY-MM-DD", parent=ctrl_card)
        range_row.addWidget(self._start_field, 1)
        range_row.addWidget(self._end_field, 1)

        query_btn = QPushButton("查詢區間", ctrl_card)
        query_btn.setProperty("variant", "primary")
        query_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        query_btn.clicked.connect(self.refresh_query)
        range_row.addWidget(query_btn, 0, Qt.AlignmentFlag.AlignBottom)
        ctrl_lay.addLayout(range_row)
        root.addWidget(ctrl_card)

        # KPI Cards
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)
        self._kpi_unique = self._make_kpi_card("不重複病人數", "0", accent=True)
        self._kpi_pos = self._make_kpi_card("異常召回人數 (BI-RADS 0)", "0")
        self._kpi_rate = self._make_kpi_card("陽性率（異常 / 總人數）", "--")
        self._kpi_lesions = self._make_kpi_card("病灶總筆數 / 檢查數", "0 / 0")
        for card, _lbl in (self._kpi_unique, self._kpi_pos, self._kpi_rate, self._kpi_lesions):
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        self._session_note = QLabel("", self)
        self._session_note.setObjectName("SectionHint")
        root.addWidget(self._session_note)

        # Daily breakdown table
        self._table = QTableWidget(0, 5, self)
        self._table.setHorizontalHeaderLabels(["日期", "不重複病人數", "異常人數", "陰性人數", "病灶數"])
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self._table, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("關閉", self)
        close_btn.setProperty("variant", "secondary")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    def _make_kpi_card(self, title: str, initial: str, *, accent: bool = False) -> tuple[QFrame, QLabel]:
        card = QFrame(self)
        card.setObjectName("StatKpiCard")
        if accent:
            card.setProperty("accent", "true")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(2)
        val_lbl = QLabel(initial, card)
        val_lbl.setObjectName("KpiValue")
        lay.addWidget(val_lbl)
        t_lbl = QLabel(title, card)
        t_lbl.setObjectName("KpiLabel")
        t_lbl.setWordWrap(True)
        lay.addWidget(t_lbl)
        return card, val_lbl

    def _apply_preset(self, key: str) -> None:
        today = date.today()
        if key == "today":
            start, end = today, today
        elif key == "week":
            start, end = today - timedelta(days=6), today
        elif key == "month":
            start, end = today.replace(day=1), today
        elif key == "prev_month":
            first_this = today.replace(day=1)
            last_prev = first_this - timedelta(days=1)
            start, end = last_prev.replace(day=1), last_prev
        else:
            start, end = today.replace(month=1, day=1), today
        self._start_field.setText(start.isoformat())
        self._end_field.setText(end.isoformat())
        self.refresh_query()

    def refresh_query(self) -> None:
        start_str = self._start_field.text() or date.today().isoformat()
        end_str = self._end_field.text() or start_str
        basis = self._basis_seg.current() or "save_date"
        summary = self._store.query_range(start_str, end_str, date_field=basis)

        self._kpi_unique[1].setText(f"{summary.unique_patients} 人")
        self._kpi_pos[1].setText(f"{summary.positive_patients} 人")
        if summary.positive_rate is None:
            self._kpi_rate[1].setText("--")
        else:
            self._kpi_rate[1].setText(f"{summary.positive_rate:.1f}%")
        self._kpi_lesions[1].setText(f"{summary.total_lesions} / {summary.unique_exams}")

        today_cnt, sess_cnt = self._store.get_today_and_session_counts()
        self._session_note.setText(
            f"今日儲存：{today_cnt} 人 ｜ 本次開啟程式累積：{sess_cnt} 人 ｜ 區間陰性人數：{summary.negative_patients} 人"
        )

        self._table.setRowCount(len(summary.daily_rows))
        for r_idx, row in enumerate(summary.daily_rows):
            vals = (
                row.stat_date,
                str(row.unique_patients),
                str(row.positive_patients),
                str(row.negative_patients),
                str(row.total_lesions),
            )
            for c_idx, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                    if c_idx == 0
                    else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                self._table.setItem(r_idx, c_idx, item)
