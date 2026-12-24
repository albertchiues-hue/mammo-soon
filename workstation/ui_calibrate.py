"""Rad Soon PySide6 Settings & live 5MP 2-port/4-port OCR diagnostic dialog."""

from __future__ import annotations

import threading
from typing import Any, Callable

from PIL import Image

from workstation import __version__
from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication, QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from workstation.config import (
    HOTKEY_CHOICES,
    REPORT_HOTKEY_CHOICES,
    MOUSE_BUTTON_CHOICES,
    THEME_CHOICES,
    TRANSPORT_CHOICES,
    UI_SCALE_CHOICES,
    ZONE_MODE_LABELS,
    save_config,
)
from workstation.serial_link import SerialSender, list_serial_ports, normalize_port_setting
from workstation.ocr_engine import (
    CaptureResult,
    MonitorInfo,
    analyze_at_cursor,
    get_monitors,
)
from workstation.ui_theme import (
    build_qss,
    compute_qt_clamped_geometry,
    compute_scale_multiplier,
    get_theme,
    make_lucide_icon,
)
from workstation.ui_widgets import RsBadge, StatusDot


def _pil_to_qpixmap(img: Image.Image) -> QPixmap:
    rgb = img.convert("RGB")
    w, h = rgb.size
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


class CalibrateDialog(QDialog):
    """Rad Soon Settings and 3-second delayed live 5MP OCR diagnostic dialog."""

    _diag_done = Signal(int, int, object)

    def __init__(
        self,
        parent: QWidget | None,
        config: dict[str, Any],
        get_cursor_pos: Callable[[], tuple[int, int]],
        on_saved: Callable[[dict[str, Any]], None],
        avail_rect: QRect | None = None,
        dpr_override: float | None = None,
        serial_sender: SerialSender | None = None,
    ) -> None:
        super().__init__(parent)
        self._serial_sender = serial_sender or SerialSender()
        self._config = dict(config)
        self._get_cursor_pos = get_cursor_pos
        self._on_saved = on_saved
        self._monitors: list[MonitorInfo] = get_monitors()
        self._zone_combos: dict[str, QComboBox] = {}
        self._raw_preview_pixmap: QPixmap | None = None
        self._countdown_timer = QTimer(self)
        self._countdown_timer.setSingleShot(True)
        self._countdown_timer.timeout.connect(self._on_countdown_finished)

        self._theme: str = str(self._config.get("theme", "dark"))
        self._scale_mult: float = 1.0

        self.setWindowTitle(f"乳攝小工具設定與 5MP OCR 測試 — Mammo Soon v{__version__}")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self._build_ui()
        self._diag_done.connect(self._show_capture_result)
        self._fit_to_screen(avail_rect=avail_rect, dpr_override=dpr_override)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        shell = QFrame(self)
        shell.setObjectName("NativeWindowShell")
        shell_lay = QVBoxLayout(shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)
        outer.addWidget(shell)

        # WindowHeader
        hdr = QFrame(shell)
        hdr.setObjectName("WindowHeader")
        hdr_lay = QVBoxLayout(hdr)
        hdr_lay.setContentsMargins(16, 12, 16, 10)
        hdr_lay.setSpacing(4)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        title = QLabel("設定與 5MP OCR 測試", hdr)
        title.setObjectName("HeaderTitle")
        row1.addWidget(title)
        row1.addWidget(RsBadge("2-port / 4-port", tone="neutral", parent=hdr))
        row1.addStretch(1)

        self._theme_btn = QToolButton(hdr)
        self._theme_btn.setProperty("variant", "icon")
        self._theme_btn.setToolTip("切換深淺主題")
        self._theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_btn.clicked.connect(self._toggle_theme)
        row1.addWidget(self._theme_btn)
        hdr_lay.addLayout(row1)

        meta = QLabel(
            "當 PACS 角落 OCR 無法辨識 R/L 時套用螢幕區域備援，並可執行 3 秒延遲現場截圖診斷",
            hdr,
        )
        meta.setObjectName("HeaderMeta")
        meta.setWordWrap(True)
        hdr_lay.addWidget(meta)
        shell_lay.addWidget(hdr)

        # Scrollable Body
        scroll = QScrollArea(shell)
        scroll.setObjectName("BodyScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = QWidget(scroll)
        body.setObjectName("BodyContent")
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(16, 12, 16, 12)
        body_lay.setSpacing(14)

        # Section 1: Trigger & Appearance
        s1_hdr = QHBoxLayout()
        s1_title = QLabel("觸發與外觀", body)
        s1_title.setObjectName("SectionTitle")
        s1_hdr.addWidget(s1_title)
        s1_hdr.addStretch(1)
        s1_hint = QLabel("支援 Windows 10 多螢幕混合 DPI", body)
        s1_hint.setObjectName("SectionHint")
        s1_hdr.addWidget(s1_hint)
        body_lay.addLayout(s1_hdr)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self._hotkey_cb = self._make_labeled_combo(
            grid, 0, 0, "鍵盤熱鍵", [(h, h) for h in HOTKEY_CHOICES], self._config.get("hotkey", "Ctrl+S"), body
        )
        self._mouse_cb = self._make_labeled_combo(
            grid, 0, 1, "滑鼠側鍵", MOUSE_BUTTON_CHOICES, self._config.get("mouse_button", "none"), body
        )
        self._theme_cb = self._make_labeled_combo(
            grid, 1, 0, "外觀主題", THEME_CHOICES, self._config.get("theme", "dark"), body
        )
        self._scale_cb = self._make_labeled_combo(
            grid, 1, 1, "介面縮放", UI_SCALE_CHOICES, self._config.get("ui_scale", "auto"), body
        )
        self._transport_cb = self._make_labeled_combo(
            grid, 2, 0, "傳送方式", TRANSPORT_CHOICES, self._config.get("transport", "serial_then_clipboard"), body
        )

        port_box = QWidget(body)
        port_vl = QVBoxLayout(port_box)
        port_vl.setContentsMargins(0, 0, 0, 0)
        port_vl.setSpacing(4)
        port_lbl = QLabel("序列埠 (COM)", port_box)
        port_lbl.setObjectName("FieldLabel")
        port_vl.addWidget(port_lbl)
        port_row = QHBoxLayout()
        port_row.setSpacing(6)
        self._serial_port_cb = QComboBox(port_box)
        self._serial_port_cb.setEditable(True)
        self._serial_port_cb.addItem("自動偵測 (auto)", "auto")
        detected_ports = list_serial_ports()
        for p in detected_ports:
            self._serial_port_cb.addItem(p, p)
        saved_port = normalize_port_setting(self._config.get("serial_port", "auto"))
        if saved_port != "auto" and saved_port not in detected_ports:
            self._serial_port_cb.addItem(saved_port, saved_port)
        p_idx = self._serial_port_cb.findData(saved_port)
        if p_idx >= 0:
            self._serial_port_cb.setCurrentIndex(p_idx)
        else:
            self._serial_port_cb.setCurrentText(saved_port)
        port_row.addWidget(self._serial_port_cb, 1)

        self._serial_test_btn = QPushButton("測試序列線", port_box)
        self._serial_test_btn.setProperty("variant", "secondary")
        self._serial_test_btn.setProperty("size", "sm")
        self._serial_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._serial_test_btn.clicked.connect(self._test_serial_connection)
        port_row.addWidget(self._serial_test_btn)
        port_vl.addLayout(port_row)
        grid.addWidget(port_box, 2, 1)
        self._report_hotkey_cb = self._make_labeled_combo(
            grid, 3, 0, "開啟右機報告視窗的熱鍵", REPORT_HOTKEY_CHOICES, self._config.get("report_hotkey", ""), body
        )
        port_note = QLabel(
            "除「僅使用剪貼簿」外，程式開著就會一直占用序列埠以保持連線；這不會開啟接收換片或自動開片。"
            "找到線後建議指定 COM 編號，以免占用其他設備的埠。", body
        )
        port_note.setObjectName("SectionHint")
        port_note.setWordWrap(True)
        grid.addWidget(port_note, 3, 1)

        self._theme_cb.currentIndexChanged.connect(self._on_theme_combo_changed)
        self._scale_cb.currentIndexChanged.connect(self._on_scale_combo_changed)
        body_lay.addLayout(grid)

        div1 = QFrame(body)
        div1.setObjectName("Divider")
        body_lay.addWidget(div1)

        # Section 2: Monitor Zones
        s2_hdr = QHBoxLayout()
        s2_title = QLabel("螢幕與 2-port / 4-port 備援規則", body)
        s2_title.setObjectName("SectionTitle")
        s2_hdr.addWidget(s2_title)
        s2_hdr.addStretch(1)
        s2_hint = QLabel(f"偵測到 {len(self._monitors)} 台螢幕", body)
        s2_hint.setObjectName("SectionHint")
        s2_hdr.addWidget(s2_hint)
        body_lay.addLayout(s2_hdr)

        mon_list = QFrame(body)
        mon_list.setObjectName("LogList")
        mon_lay = QVBoxLayout(mon_list)
        mon_lay.setContentsMargins(0, 0, 0, 0)
        mon_lay.setSpacing(0)

        zones = self._config.get("monitor_zones", {}) or {}
        zone_items = list(ZONE_MODE_LABELS.items())
        for idx, m in enumerate(self._monitors):
            row = QFrame(mon_list)
            row.setObjectName("LogRow")
            row.setProperty("last", "true" if idx == len(self._monitors) - 1 else "false")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 7, 10, 7)
            rl.setSpacing(8)

            rl.addWidget(RsBadge(f"#{m.index}", tone="neutral", mono=True, parent=row))
            if m.is_5mp_portrait:
                rl.addWidget(RsBadge("5MP 直立", tone="accent", parent=row))

            spec = QLabel(f"{m.width}×{m.height}  (X={m.left}, Y={m.top})", row)
            spec.setObjectName("LogText")
            rl.addWidget(spec, 1)

            cb = QComboBox(row)
            for code, lbl in zone_items:
                cb.addItem(lbl, code)
            cur_code = zones.get(str(m.index), "auto")
            c_idx = cb.findData(cur_code)
            cb.setCurrentIndex(max(0, c_idx))
            cb.setMinimumWidth(200)
            rl.addWidget(cb)

            self._zone_combos[str(m.index)] = cb
            mon_lay.addWidget(row)

        body_lay.addWidget(mon_list)

        div2 = QFrame(body)
        div2.setObjectName("Divider")
        body_lay.addWidget(div2)

        # Section 3: Live Diagnostic
        s3_hdr = QHBoxLayout()
        s3_title = QLabel("現場 PACS 截圖與 OCR 驗證", body)
        s3_title.setObjectName("SectionTitle")
        s3_hdr.addWidget(s3_title)
        s3_hdr.addStretch(1)
        self._test_btn = QPushButton("延遲 3 秒測試截圖與 OCR", body)
        self._test_btn.setProperty("variant", "secondary")
        self._test_btn.setProperty("size", "sm")
        self._test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._test_btn.clicked.connect(self._start_delayed_test)
        s3_hdr.addWidget(self._test_btn)
        body_lay.addLayout(s3_hdr)

        s3_hint = QLabel("粗白框[R/L] = 側別 · 雙線框[ACT] = 尺標 · 細灰框 = 其他文字 · 黑白準心 = 游標", body)
        s3_hint.setObjectName("SectionHint")
        s3_hint.setWordWrap(True)
        body_lay.addWidget(s3_hint)

        split = QSplitter(Qt.Orientation.Horizontal, body)
        split.setChildrenCollapsible(False)

        self._preview_lbl = QLabel(
            "點擊右上角按鈕後，把滑鼠移到 PACS 影像病灶處靜待 3 秒…", split
        )
        self._preview_lbl.setObjectName("PreviewBox")
        self._preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_lbl.setWordWrap(True)
        self._preview_lbl.setMinimumHeight(210)
        self._preview_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        split.addWidget(self._preview_lbl)

        self._log_edit = QPlainTextEdit(split)
        self._log_edit.setObjectName("OcrLog")
        self._log_edit.setReadOnly(True)
        self._log_edit.setPlainText("尚未執行 OCR 診斷。")
        self._log_edit.setMinimumHeight(210)
        split.addWidget(self._log_edit)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)

        body_lay.addWidget(split, 1)

        scroll.setWidget(body)
        shell_lay.addWidget(scroll, 1)

        # Pinned ActionBar
        self._footer = QFrame(shell)
        self._footer.setObjectName("ActionBar")
        foot_lay = QHBoxLayout(self._footer)
        foot_lay.setContentsMargins(16, 10, 16, 10)
        foot_lay.setSpacing(8)

        self._status_dot = StatusDot(self._footer, tone="accent", theme_name=self._theme)
        foot_lay.addWidget(self._status_dot)

        self._status_lbl = QLabel("準備就緒", self._footer)
        self._status_lbl.setObjectName("StatusText")
        self._status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        foot_lay.addWidget(self._status_lbl, 1)

        self._cancel_btn = QPushButton("取消", self._footer)
        self._cancel_btn.setProperty("variant", "secondary")
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.clicked.connect(self.reject)
        foot_lay.addWidget(self._cancel_btn)

        esc_kbd = QLabel("Esc", self._footer)
        esc_kbd.setProperty("role", "kbd")
        foot_lay.addWidget(esc_kbd)

        self._save_btn = QPushButton("儲存設定", self._footer)
        self._save_btn.setProperty("variant", "primary")
        self._save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_btn.clicked.connect(self._save)
        foot_lay.addWidget(self._save_btn)

        shell_lay.addWidget(self._footer)

        QShortcut(QKeySequence("Escape"), self, activated=self.reject)

    def _make_labeled_combo(
        self,
        grid: QGridLayout,
        row: int,
        col: int,
        label: str,
        items: list[tuple[str, str]],
        current_val: str,
        parent: QWidget,
    ) -> QComboBox:
        box = QWidget(parent)
        vl = QVBoxLayout(box)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(4)
        lbl = QLabel(label, box)
        lbl.setObjectName("FieldLabel")
        vl.addWidget(lbl)
        cb = QComboBox(box)
        for code, text in items:
            cb.addItem(text, code)
        idx = cb.findData(current_val)
        cb.setCurrentIndex(max(0, idx))
        vl.addWidget(cb)
        grid.addWidget(box, row, col)
        return cb

    def _apply_theme_and_scale(self, theme_name: str, scale_mult: float) -> None:
        self._theme = "light" if str(theme_name).lower() == "light" else "dark"
        self._scale_mult = scale_mult
        self.setStyleSheet(build_qss(self._theme, scale_mult))
        t = get_theme(self._theme)
        icon_sz = max(12, round(14 * scale_mult))
        self._theme_btn.setIcon(
            make_lucide_icon("sun" if self._theme == "dark" else "moon", t["text_secondary"], icon_sz)
        )
        self._theme_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._test_btn.setIcon(make_lucide_icon("crop", t["text_primary"], icon_sz))
        self._test_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._status_dot.set_status("accent", self._theme)

    def _fit_to_screen(
        self,
        *,
        avail_rect: QRect | None = None,
        dpr_override: float | None = None,
    ) -> None:
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        avail = avail_rect if avail_rect is not None else (
            scr.availableGeometry() if scr is not None else QRect(0, 0, 1920, 1040)
        )
        dpr = dpr_override if dpr_override is not None else (
            float(scr.devicePixelRatio() or 1.0) if scr is not None else 1.0
        )
        scale_val = self._scale_cb.currentData() if hasattr(self, "_scale_cb") else self._config.get("ui_scale", "auto")
        mult = compute_scale_multiplier(scale_val, dpr)
        self._apply_theme_and_scale(self._theme, mult)

        x, y, w, h = compute_qt_clamped_geometry(
            avail.x(),
            avail.y(),
            avail.x(),
            avail.y(),
            avail.width(),
            avail.height(),
            round(920 * mult),
            round(740 * mult),
            anchor_mode="center",
            margin=20,
            min_w=min(avail.width() - 16, 480),
            min_h=min(avail.height() - 16, 360),
        )
        self.setMinimumSize(min(w, 420), min(h, 320))
        self.setGeometry(x, y, w, h)

    def _toggle_theme(self) -> None:
        next_theme = "light" if self._theme == "dark" else "dark"
        idx = self._theme_cb.findData(next_theme)
        if idx >= 0:
            self._theme_cb.setCurrentIndex(idx)

    def _on_theme_combo_changed(self) -> None:
        val = str(self._theme_cb.currentData() or "dark")
        self._apply_theme_and_scale(val, self._scale_mult)

    def _on_scale_combo_changed(self) -> None:
        self._fit_to_screen()

    def _selected_serial_port(self) -> str:
        cur_txt = self._serial_port_cb.currentText().strip()
        if "auto" in cur_txt.lower():
            return "auto"
        data = self._serial_port_cb.currentData()
        if data and str(self._serial_port_cb.itemText(self._serial_port_cb.currentIndex())).strip() == cur_txt:
            return normalize_port_setting(str(data))
        return normalize_port_setting(cur_txt)

    def _test_serial_connection(self) -> None:
        port_setting = self._selected_serial_port()
        res = self._serial_sender.test_connection(port_setting)
        if res.ok:
            self._status_lbl.setText(res.message)
            self._status_dot.set_status("success", self._theme)
        else:
            self._status_lbl.setText(res.message)
            self._status_dot.set_status("warning", self._theme)

    def _start_delayed_test(self) -> None:
        self._test_btn.setEnabled(False)
        self._test_btn.setText("3 秒後擷取...")
        self._status_lbl.setText("請將游標移至 PACS 影像病灶處...")
        self.hide()
        self._countdown_timer.start(3000)

    def _on_countdown_finished(self) -> None:
        mx, my = self._get_cursor_pos()
        tmp_cfg = self._collect_config()
        threading.Thread(
            target=self._run_capture_worker, args=(mx, my, tmp_cfg), daemon=True
        ).start()

    def _run_capture_worker(self, mx: int, my: int, tmp_cfg: dict[str, Any]) -> None:
        res = analyze_at_cursor(mx, my, tmp_cfg, include_preview=True)
        self._diag_done.emit(mx, my, res)

    def _show_capture_result(self, mx: int, my: int, res: CaptureResult) -> None:
        self.show()
        self.raise_()
        self.activateWindow()
        self._test_btn.setEnabled(True)
        self._test_btn.setText("延遲 3 秒測試截圖與 OCR")

        if res.preview_image is not None:
            self._raw_preview_pixmap = _pil_to_qpixmap(res.preview_image)
            self._refresh_preview_pixmap()
        else:
            self._raw_preview_pixmap = None
            self._preview_lbl.setPixmap(QPixmap())
            self._preview_lbl.setText(f"無法產生預覽：{res.error or '未知錯誤'}")

        lines = [
            f"OCR 模式: {res.ocr_mode or '-'} ({res.ocr_backend or '-'}) · 擷取 {res.capture_ms:.0f} ms · OCR 耗時 {res.elapsed_ms:.0f} ms",
            f"游標螢幕座標: ({mx}, {my})",
            f"相對螢幕座標: ({int(res.cursor_rel_x)}, {int(res.cursor_rel_y)})",
            f"判讀側別: {res.side or '未知'}",
            f"判讀來源: {res.side_source}",
            f"攝影日期 (Study Date): {res.study_date or '未偵測'} ({res.study_date_source})",
            f"病歷號候選 (PID): {', '.join(res.pid_candidates) if res.pid_candidates else '無'}",
            "---",
            f"抓到尺標數值 ({len(res.measurements)}):",
        ]
        for m in res.measurements:
            lines.append(
                f"  - {m.value_cm} cm ({m.raw_text}) [{m.scope}/{m.source_pass} {m.score:.2f} @({int(m.cx)},{int(m.cy)})]"
            )
        lines.append("---")
        lines.append(f"全部 OCR 文字 ({len(res.all_boxes)}):")
        for b in res.all_boxes[:35]:
            lines.append(f"  [{b.source_pass}] {b.text} ({b.score:.2f}) @({int(b.cx)},{int(b.cy)})")

        self._log_edit.setPlainText("\n".join(lines))
        if res.error:
            self._status_lbl.setText("OCR 測試完成（含警告）")
            self._status_dot.set_status("warning", self._theme)
        else:
            self._status_lbl.setText(f"OCR 測試完成 ({res.elapsed_ms:.0f} ms)")
            self._status_dot.set_status("success", self._theme)

    def _refresh_preview_pixmap(self) -> None:
        if self._raw_preview_pixmap is None:
            return
        target = self._preview_lbl.size()
        w = max(120, target.width() - 12)
        h = max(120, target.height() - 12)
        scaled = self._raw_preview_pixmap.scaled(
            w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        self._preview_lbl.setText("")
        self._preview_lbl.setPixmap(scaled)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_preview_pixmap()

    def _collect_config(self) -> dict[str, Any]:
        cfg = dict(self._config)
        cfg["hotkey"] = str(self._hotkey_cb.currentData() or "F2")
        cfg["report_hotkey"] = str(self._report_hotkey_cb.currentData() or "")
        cfg["mouse_button"] = str(self._mouse_cb.currentData() or "none")
        cfg["theme"] = str(self._theme_cb.currentData() or "dark")
        cfg["ui_scale"] = str(self._scale_cb.currentData() or "auto")
        cfg["transport"] = str(self._transport_cb.currentData() or "serial_then_clipboard")
        cfg["serial_port"] = self._selected_serial_port()
        zones = dict(cfg.get("monitor_zones", {}) or {})
        for idx_str, cb in self._zone_combos.items():
            zones[idx_str] = str(cb.currentData() or "auto")
        cfg["monitor_zones"] = zones
        return cfg

    def _save(self) -> None:
        new_cfg = self._collect_config()
        save_config(new_cfg)
        self._on_saved(new_cfg)
        self._status_lbl.setText("設定已儲存並套用")
        self._status_dot.set_status("success", self._theme)
        QTimer.singleShot(650, self.accept)

    def closeEvent(self, event) -> None:
        self._countdown_timer.stop()
        super().closeEvent(event)
