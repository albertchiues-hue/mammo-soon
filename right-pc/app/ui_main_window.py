"""Main PySide6 chromatic Rad Soon window for Right-PC mammography structured reporting."""

from __future__ import annotations

from collections import OrderedDict
from datetime import date
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app import __version__
from app.comparison_loader import ComparisonLoader
from app import handoff_progress
from app.ui_comparison import ComparisonDialog
from app.config import (
    DEFAULT_HOSPITAL,
    DEFAULT_RADIOLOGIST,
    DEFAULT_REPORT_API_URL,
    RADIOLOGIST_OPTIONS,
    RIS_ALLOWED_RADIOLOGISTS,
    is_radiologist_allowed,
    odt_eligible,
    match_radiologist_option,
    resolve_hospital_for_exam_code,
    save_config,
)
from app.odt_exporter import generate_odt_bytes
from app.report_api_client import (
    build_local_save_filename,
    load_report_state,
    upload_report_and_state,
)
from app.report_generator import (
    ASSOCIATED_ITEM5_DETAILS,
    ASSOCIATED_ITEM_LABELS,
    build_form_data,
    comparison_from_report,
    generate_birads_report,
    replace_comparison_in_report,
    replace_density_in_report,
    report_header,
    validate_all_findings,
)
from app.stats_store import StatsStore
from app.ui_stats_dialog import StatsDialog
from app.ui_theme_color import (
    ColorBanner,
    ColorBadge,
    ColorChoiceGroup,
    density_selector,
    ColorStatusDot,
    ColorTextField,
    FlowLayout,
    apply_color_palette,
    build_color_qss,
    compute_qt_clamped_geometry,
    compute_scale_multiplier,
    get_color_theme,
    make_color_icon,
    repolish,
)
from bridge import exam_day, mammo_ris_inject, prior_comparison
from bridge import prior_sync as sync
from workstation.clipboard_win import get_clipboard_text, set_clipboard_text
from workstation.serial_link import list_serial_ports, normalize_port_setting
from workstation.schema import (
    ASYM_TYPE_OPTIONS,
    CALC_DISTRIBUTION_OPTIONS,
    CALC_MORPHOLOGY_OPTIONS,
    DEPTH_OPTIONS,
    FINDING_TYPES,
    HEMISPHERE_OPTIONS,
    MASS_DENSITY_OPTIONS,
    MASS_MARGIN_OPTIONS,
    MASS_SHAPE_OPTIONS,
    QUADRANT_OPTIONS,
    SIDE_OPTIONS_2,
    SIDE_OPTIONS_4,
    decode_payload_meta,
    normalize_finding,
    payload_key,
)

# The workstation asks about its latest payload only; the rest is for old text on a shared clipboard
_REMEMBERED_PAYLOADS = 500

_SECTION_META: dict[str, tuple[str, str]] = {
    "mass": ("1. Mass", "+ 新增 Mass"),
    "calc": ("2. Calcifications", "+ 新增 Calcifications"),
    "asym": ("3. Asymmetry", "+ 新增 Asymmetry"),
    "arch": ("4. Architectural Distortion", "+ 新增 Arch. Distortion"),
}

_CARD_TITLES: dict[str, str] = {
    "mass": "Mass",
    "calc": "Calcifications",
    "asym": "Asymmetry",
    "arch": "Architectural Distortion",
}


class FindingCardWidget(QFrame):
    """Dynamic finding instance card matching mammo.html lesion fields."""

    changed = Signal()
    deleteRequested = Signal(object)

    def __init__(self, ftype: str, index_num: int, theme_name: str = "light", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ftype = ftype
        self._theme = theme_name
        self.setObjectName("FindingCard")
        self.setProperty("has_error", "false")

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        # Header
        hdr = QFrame(self)
        hdr.setObjectName("FindingHeader")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(0, 0, 0, 6)
        hdr_lay.setSpacing(8)

        self._title_lbl = QLabel(f"{_CARD_TITLES.get(ftype, ftype)} #{index_num}", hdr)
        self._title_lbl.setObjectName("SectionCardTitle")
        hdr_lay.addWidget(self._title_lbl)
        hdr_lay.addStretch(1)

        self._del_btn = QPushButton("刪除", hdr)
        self._del_btn.setProperty("variant", "danger_soft")
        self._del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._del_btn.clicked.connect(lambda: self.deleteRequested.emit(self))
        hdr_lay.addWidget(self._del_btn)
        root.addWidget(hdr)

        self._groups: dict[str, ColorChoiceGroup] = {}
        side_opts = SIDE_OPTIONS_4 if ftype in ("mass", "calc") else SIDE_OPTIONS_2
        self._groups["side"] = ColorChoiceGroup("Side", side_opts, mode="single", theme_name=theme_name, parent=self)
        root.addWidget(self._groups["side"])

        if ftype == "asym":
            self._groups["asymType"] = ColorChoiceGroup(
                "Type", ASYM_TYPE_OPTIONS, mode="single", theme_name=theme_name, parent=self
            )
            root.addWidget(self._groups["asymType"])

        self._groups["quadrant"] = ColorChoiceGroup(
            "Quadrant", QUADRANT_OPTIONS, mode="multi", theme_name=theme_name, parent=self
        )
        root.addWidget(self._groups["quadrant"])

        self._groups["hemisphere"] = ColorChoiceGroup(
            "One view only", HEMISPHERE_OPTIONS, mode="single", theme_name=theme_name, parent=self
        )
        root.addWidget(self._groups["hemisphere"])

        self._groups["depth"] = ColorChoiceGroup(
            "Depth", DEPTH_OPTIONS, mode="single", theme_name=theme_name, parent=self
        )
        root.addWidget(self._groups["depth"])

        # Numeric row (Distance + Size for Mass)
        num_row = QHBoxLayout()
        num_row.setContentsMargins(0, 0, 0, 0)
        num_row.setSpacing(12)
        self._dist_field = ColorTextField("Distance from nipple", placeholder="e.g. 4.5", unit="cm", parent=self)
        self._dist_field.textChanged.connect(self._emit_changed)
        num_row.addWidget(self._dist_field, 1)

        self._size_field: ColorTextField | None = None
        if ftype == "mass":
            self._size_field = ColorTextField("Size", placeholder="e.g. 1.2", unit="cm", parent=self)
            self._size_field.textChanged.connect(self._emit_changed)
            num_row.addWidget(self._size_field, 1)
        else:
            num_row.addStretch(1)
        root.addLayout(num_row)

        if ftype == "mass":
            self._groups["shape"] = ColorChoiceGroup(
                "Shape", MASS_SHAPE_OPTIONS, mode="single", theme_name=theme_name, parent=self
            )
            self._groups["margin"] = ColorChoiceGroup(
                "Margin", MASS_MARGIN_OPTIONS, mode="single", theme_name=theme_name, parent=self
            )
            self._groups["density"] = ColorChoiceGroup(
                "Density", MASS_DENSITY_OPTIONS, mode="single", theme_name=theme_name, parent=self
            )
            root.addWidget(self._groups["shape"])
            root.addWidget(self._groups["margin"])
            root.addWidget(self._groups["density"])
        elif ftype == "calc":
            self._groups["distribution"] = ColorChoiceGroup(
                "Distribution", CALC_DISTRIBUTION_OPTIONS, mode="single", theme_name=theme_name, parent=self
            )
            self._groups["morphology"] = ColorChoiceGroup(
                "Morphology", CALC_MORPHOLOGY_OPTIONS, mode="single", theme_name=theme_name, parent=self
            )
            root.addWidget(self._groups["distribution"])
            root.addWidget(self._groups["morphology"])

        # Wire mutual exclusion + change propagation
        self._groups["quadrant"].changed.connect(self._on_quadrant_changed)
        self._groups["hemisphere"].changed.connect(self._on_hemisphere_changed)
        for key, grp in self._groups.items():
            if key not in ("quadrant", "hemisphere"):
                grp.changed.connect(self._emit_changed)

    def _emit_changed(self, *_args: Any) -> None:
        self.set_error(False)
        self.changed.emit()

    def _on_quadrant_changed(self) -> None:
        if self._groups["quadrant"].get():
            self._groups["hemisphere"].clear()
        self._emit_changed()

    def _on_hemisphere_changed(self) -> None:
        if self._groups["hemisphere"].get():
            self._groups["quadrant"].clear()
        self._emit_changed()

    def set_index(self, index_num: int) -> None:
        self._title_lbl.setText(f"{_CARD_TITLES.get(self.ftype, self.ftype)} #{index_num}")

    def set_error(self, has_error: bool) -> None:
        val = "true" if has_error else "false"
        if self.property("has_error") != val:
            self.setProperty("has_error", val)
            repolish(self)

    def refresh_theme(self, theme_name: str) -> None:
        self._theme = theme_name
        t = get_color_theme(theme_name)
        self._del_btn.setIcon(make_color_icon("trash", t["danger"], 12))
        for grp in self._groups.values():
            grp.refresh_theme(theme_name)

    def to_finding(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.ftype,
            "side": self._groups["side"].get(),
            "quadrant": self._groups["quadrant"].get() or None,
            "hemisphere": self._groups["hemisphere"].get(),
            "depth": self._groups["depth"].get(),
            "distance": self._dist_field.text(),
        }
        if self.ftype == "mass":
            out["size"] = self._size_field.text() if self._size_field else ""
            out["shape"] = self._groups["shape"].get()
            out["margin"] = self._groups["margin"].get()
            out["density"] = self._groups["density"].get()
        elif self.ftype == "calc":
            out["distribution"] = self._groups["distribution"].get()
            out["morphology"] = self._groups["morphology"].get()
        elif self.ftype == "asym":
            out["asymType"] = self._groups["asymType"].get()
        return out

    def load_finding(self, data: dict[str, Any]) -> None:
        self._groups["side"].set(data.get("side"))
        if data.get("hemisphere"):
            self._groups["quadrant"].clear()
            self._groups["hemisphere"].set(data.get("hemisphere"))
        else:
            self._groups["hemisphere"].clear()
            self._groups["quadrant"].set(data.get("quadrant"))
        self._groups["depth"].set(data.get("depth"))
        self._dist_field.setText(str(data.get("distance") or ""))

        if self.ftype == "mass":
            if self._size_field:
                self._size_field.setText(str(data.get("size") or ""))
            self._groups["shape"].set(data.get("shape"))
            self._groups["margin"].set(data.get("margin"))
            self._groups["density"].set(data.get("density"))
        elif self.ftype == "calc":
            self._groups["distribution"].set(data.get("distribution"))
            self._groups["morphology"].set(data.get("morphology"))
        elif self.ftype == "asym":
            self._groups["asymType"].set(data.get("asymType"))


class SettingsDialog(QDialog):
    """Settings modal for Right-PC App (Report API URL, hospital, radiologist, clipboard, theme)."""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        theme_name: str = "light",
        scale_mult: float = 1.0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._cfg = dict(cfg)
        self.setWindowTitle("Mammo Soon 右側設定")
        self.resize(520, 440)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        self._api_field = ColorTextField("Report API 網址 (report_api.php)", mono=False, parent=self)
        self._api_field.setText(str(cfg.get("report_api_url") or DEFAULT_REPORT_API_URL))
        lay.addWidget(self._api_field)

        self._hosp_field = ColorTextField("預設醫院名稱", mono=False, parent=self)
        self._hosp_field.setText(str(cfg.get("default_hospital") or DEFAULT_HOSPITAL))
        lay.addWidget(self._hosp_field)

        rad_lbl = QLabel("預設放射科醫師", self)
        rad_lbl.setObjectName("FieldLabel")
        lay.addWidget(rad_lbl)
        self._rad_combo = QComboBox(self)
        self._rad_combo.setEditable(True)
        self._rad_combo.addItems(RADIOLOGIST_OPTIONS)
        self._rad_combo.setCurrentText(str(cfg.get("default_radiologist") or DEFAULT_RADIOLOGIST))
        lay.addWidget(self._rad_combo)

        self._serial_chk = QCheckBox("啟用 USB 序列線（接收左機病灶、叫片與取消、查詢左機狀態）", self)
        self._serial_chk.setChecked(bool(cfg.get("serial_enabled", True)))
        self._serial_chk.setToolTip("關閉後，叫片與病灶只能走剪貼簿，也無法取消叫片、確認左機狀態或遠端停止。")
        lay.addWidget(self._serial_chk)

        port_row = QHBoxLayout()
        port_row.setSpacing(8)
        port_lbl = QLabel("序列埠 (COM)", self)
        port_lbl.setObjectName("FieldLabel")
        port_row.addWidget(port_lbl)
        self._serial_port_combo = QComboBox(self)
        self._serial_port_combo.setEditable(True)
        self._serial_port_combo.addItem("自動偵測 (auto)", "auto")
        detected_ports = list_serial_ports()
        for p in detected_ports:
            self._serial_port_combo.addItem(p, p)
        saved_port = normalize_port_setting(cfg.get("serial_port", "auto"))
        if saved_port != "auto" and saved_port not in detected_ports:
            self._serial_port_combo.addItem(saved_port, saved_port)
        p_idx = self._serial_port_combo.findData(saved_port)
        if p_idx >= 0:
            self._serial_port_combo.setCurrentIndex(p_idx)
        else:
            self._serial_port_combo.setCurrentText(saved_port)
        port_row.addWidget(self._serial_port_combo, 1)
        lay.addLayout(port_row)

        self._auto_clip_chk = QCheckBox("背景自動監聽左側傳來的剪貼簿病灶", self)
        self._auto_clip_chk.setChecked(bool(cfg.get("auto_clipboard", True)))
        lay.addWidget(self._auto_clip_chk)

        lay.addStretch(1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("取消", self)
        cancel_btn.setProperty("variant", "secondary")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)

        save_btn = QPushButton("儲存設定", self)
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self.accept)
        btns.addWidget(save_btn)
        lay.addLayout(btns)

        apply_color_palette(self, theme_name)
        self.setStyleSheet(build_color_qss(theme_name, scale_mult))

    def _selected_serial_port(self) -> str:
        cur_txt = self._serial_port_combo.currentText().strip()
        if "auto" in cur_txt.lower():
            return "auto"
        data = self._serial_port_combo.currentData()
        if data and str(self._serial_port_combo.itemText(self._serial_port_combo.currentIndex())).strip() == cur_txt:
            return normalize_port_setting(str(data))
        return normalize_port_setting(cur_txt)

    def result_config(self) -> dict[str, Any]:
        out = dict(self._cfg)
        out["report_api_url"] = self._api_field.text() or DEFAULT_REPORT_API_URL
        out["default_hospital"] = self._hosp_field.text() or DEFAULT_HOSPITAL
        out["default_radiologist"] = self._rad_combo.currentText().strip() or DEFAULT_RADIOLOGIST
        out["serial_enabled"] = bool(self._serial_chk.isChecked())
        out["serial_port"] = self._selected_serial_port()
        out["auto_clipboard"] = bool(self._auto_clip_chk.isChecked())
        return out


class RightPcMainWindow(QWidget):
    """Chromatic Rad Soon native desktop structured reporting app for Right PC."""

    def __init__(
        self,
        config_getter: Callable[[], dict[str, Any]],
        stats_store: StatsStore,
        *,
        on_config_changed: Callable[[dict[str, Any]], None] | None = None,
        ris_demographics_reader: Callable[[], dict[str, Any]] | None = None,
        ris_injector: Callable[..., mammo_ris_inject.InjectResult] | None = None,
        report_uploader: Callable[..., dict[str, Any]] | None = None,
        report_loader: Callable[..., dict[str, Any] | None] | None = None,
        clipboard_reader: Callable[[], str] | None = None,
        clipboard_writer: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(None)
        self._get_config = config_getter
        self._stats = stats_store
        self._on_config_changed = on_config_changed
        self._read_ris_demographics = ris_demographics_reader or mammo_ris_inject.read_ris_patient_demographics
        self._inject_ris = ris_injector or mammo_ris_inject.inject_mammo_report
        self._upload_report = report_uploader or upload_report_and_state
        self._load_report = report_loader or load_report_state
        self._read_clipboard = clipboard_reader or get_clipboard_text
        self._write_clipboard = clipboard_writer or set_clipboard_text

        cfg = self._get_config()
        self._theme: str = str(cfg.get("theme", "light"))
        self._scale_mult: float = 1.0
        self._applied_qss_key: tuple[str, float] | None = None
        self._report_manual_override: bool = False
        self._suppress_report_dirty: bool = False
        self._pending_payload: dict[str, Any] | None = None
        # What became of each workstation payload, by payload_key(). COM threads read it, so an entry is
        # only ever replaced as a whole
        self._payload_states: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._last_ris_pid: str = ""
        self._last_ris_acc: str = ""
        self._ris_remark: str = ""
        self._cards_by_type: dict[str, list[FindingCardWidget]] = {t: [] for t in FINDING_TYPES}
        self._section_layouts: dict[str, QVBoxLayout] = {}
        self._add_btns: dict[str, QPushButton] = {}
        self._assoc_checks: dict[int, QCheckBox] = {}
        self._assoc_side_groups: dict[int, ColorChoiceGroup] = {}
        self._item5_sub_wrap: QWidget | None = None
        self._item5_detail_group: ColorChoiceGroup | None = None
        self._item9_body_wrap: QWidget | None = None
        self._others_edit: QPlainTextEdit | None = None

        self.setWindowTitle(f"Mammo Soon Right-PC v{__version__}")
        self._build_ui()
        self._comparison = ""
        self._comparison_state = "none"
        self._comparison_rows: tuple[tuple[str, str], ...] = ()
        self._applied_prior = None
        self._server_report_loaded = False
        self._current_prior_case: tuple[str, str, int] | None = None
        self._claimed_case: tuple[str, str, int] | None = None  # what the last RIS write was for
        self._handoff_recorder = handoff_progress.Recorder()
        self._claimed_order: dict[str, str] | None = None  # verifiedOrder of that write, None without proof
        # The order the form's content belongs to, see handoff_progress.order_of. Only another
        # proven order or an emptied form replaces it, never a reading that proves nothing.
        self._form_order: dict[str, Any] | None = None
        self._held = ""  # why the last reading was not taken over into the form
        self._prior_clash = ""  # the shared folder knows this order with another exam day
        self._imaged_side = ""
        self._side_automatic = False  # filled in from the draft, not chosen by the physician
        self._mastectomy = ()
        self._prior_loading = False
        self._prior_verified = None  # the draft on screen as it was read last, or that there was none
        self._date_notice = ""  # shown while the draft is read again; the result completes it
        self._order_name = ""
        self._ris_exam_day = ""  # RIS date of the exam in the fields; the date field may show another
        self._first_exam_day = ""  # the first one RIS gave for this order; it never has a second one
        self._exam_anomaly = ""  # RIS gave this order another exam day later on
        self._prior_loader = ComparisonLoader(self, self._apply_prior)
        # The draft belongs to the patient and accession. The exam date is not part of
        # that identity: the left workstation's OCR date may differ from RIS, and a
        # differing date must never clear the assistant draft or comparison.
        for field in (self._pid_field, self._acc_field):
            field.textChanged.connect(self._invalidate_prior)
        self._apply_defaults_from_config()
        self._refresh_odt_route()
        self._apply_theme_and_scale(self._theme, 1.0)
        self._refresh_stats_pill()
        self._update_ris_gate_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._shell = QFrame(self)
        self._shell.setObjectName("NativeWindowShell")
        shell_lay = QVBoxLayout(self._shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)
        outer.addWidget(self._shell)

        # --- Header ---
        self._header = QFrame(self._shell)
        self._header.setObjectName("WindowHeader")
        hdr_lay = QVBoxLayout(self._header)
        hdr_lay.setContentsMargins(16, 10, 16, 10)
        hdr_lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        title_lbl = QLabel("Mammo Soon 乳攝結構化報告", self._header)
        title_lbl.setObjectName("HeaderTitle")
        row1.addWidget(title_lbl)

        self._ver_badge = ColorBadge(f"v{__version__}", tone="accent", mono=True, parent=self._header)
        row1.addWidget(self._ver_badge)
        row1.addStretch(1)

        self._stats_btn = QPushButton("今日已儲存：0 人（本次：0 人）", self._header)
        self._stats_btn.setObjectName("StatsPill")
        self._stats_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stats_btn.clicked.connect(self.open_stats_dialog)
        row1.addWidget(self._stats_btn)

        self._theme_btn = QToolButton(self._header)
        self._theme_btn.setProperty("variant", "icon")
        self._theme_btn.setToolTip("切換淺色／深色主題")
        self._theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_btn.clicked.connect(self._toggle_theme)
        row1.addWidget(self._theme_btn)

        self._scale_combo = QComboBox(self._header)
        self._scale_combo.addItems(["Auto", "100%", "125%", "150%", "175%", "200%"])
        cur_scale = str(self._get_config().get("ui_scale", "auto"))
        idx = self._scale_combo.findText(cur_scale, Qt.MatchFlag.MatchFixedString)
        self._scale_combo.setCurrentIndex(max(0, idx))
        self._scale_combo.currentTextChanged.connect(self._on_scale_changed)
        row1.addWidget(self._scale_combo)

        self._settings_btn = QToolButton(self._header)
        self._settings_btn.setProperty("variant", "icon")
        self._settings_btn.setToolTip("設定")
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.clicked.connect(self.open_settings_dialog)
        row1.addWidget(self._settings_btn)
        hdr_lay.addLayout(row1)

        row2_host = QWidget(self._header)
        row2 = FlowLayout(row2_host, margin=0, h_spacing=8, v_spacing=6)
        ris_pill = QWidget(row2_host)
        ris_pill_lay = QHBoxLayout(ris_pill)
        ris_pill_lay.setContentsMargins(0, 0, 0, 0)
        ris_pill_lay.setSpacing(6)
        self._ris_dot = ColorStatusDot(ris_pill, tone="neutral", theme_name=self._theme)
        ris_pill_lay.addWidget(self._ris_dot)
        self._ris_badge = ColorBadge("RIS 待機中", tone="neutral", parent=ris_pill)
        ris_pill_lay.addWidget(self._ris_badge)
        row2.addWidget(ris_pill)

        self._sync_ris_btn = QPushButton("從 RIS 同步", row2_host)
        self._sync_ris_btn.setProperty("variant", "secondary")
        self._sync_ris_btn.setProperty("size", "sm")
        self._sync_ris_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_ris_btn.clicked.connect(lambda: self.sync_from_ris(load_server_if_new=True))
        row2.addWidget(self._sync_ris_btn)

        self._load_srv_btn = QPushButton("載入伺服器舊檔", row2_host)
        self._load_srv_btn.setProperty("variant", "secondary")
        self._load_srv_btn.setProperty("size", "sm")
        self._load_srv_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._load_srv_btn.clicked.connect(self.load_existing_from_server)
        row2.addWidget(self._load_srv_btn)

        self._clear_btn = QPushButton("清空表單", row2_host)
        self._clear_btn.setProperty("variant", "ghost")
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.clicked.connect(self.clear_form)
        row2.addWidget(self._clear_btn)
        hdr_lay.addWidget(row2_host)

        shell_lay.addWidget(self._header)

        # --- Banners ---
        banner_wrap = QWidget(self._shell)
        bw_lay = QVBoxLayout(banner_wrap)
        bw_lay.setContentsMargins(16, 8, 16, 0)
        bw_lay.setSpacing(6)

        self._mismatch_banner = ColorBanner("danger", self._theme, banner_wrap)
        self._btn_resync_apply = QPushButton("重新同步 RIS 並套用", self._mismatch_banner.actions_host)
        self._btn_resync_apply.setProperty("variant", "secondary")
        self._btn_resync_apply.setProperty("size", "sm")
        self._btn_resync_apply.clicked.connect(self._resync_and_apply_pending)
        self._btn_force_apply = QPushButton("仍強制套用", self._mismatch_banner.actions_host)
        self._btn_force_apply.setProperty("variant", "danger_soft")
        self._btn_force_apply.clicked.connect(self._force_apply_pending)
        self._btn_skip_pending = QPushButton("略過", self._mismatch_banner.actions_host)
        self._btn_skip_pending.setProperty("variant", "ghost")
        self._btn_skip_pending.clicked.connect(self._clear_pending_payload)
        self._mismatch_banner.actions_layout.addWidget(self._btn_resync_apply)
        self._mismatch_banner.actions_layout.addWidget(self._btn_force_apply)
        self._mismatch_banner.actions_layout.addWidget(self._btn_skip_pending)
        self._mismatch_banner.actions_host.show()
        bw_lay.addWidget(self._mismatch_banner)

        self._remark_banner = ColorBanner("warning", self._theme, banner_wrap)
        self._remark_banner._text_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bw_lay.addWidget(self._remark_banner)

        self._status_banner = ColorBanner("success", self._theme, banner_wrap)
        bw_lay.addWidget(self._status_banner)
        shell_lay.addWidget(banner_wrap)

        # --- Scrollable Body ---
        self._scroll = QScrollArea(self._shell)
        self._scroll.setObjectName("BodyScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._body = QWidget(self._scroll)
        self._body.setObjectName("BodyContent")
        body_lay = QVBoxLayout(self._body)
        body_lay.setContentsMargins(16, 12, 16, 16)
        body_lay.setSpacing(12)

        body_lay.addWidget(self._build_patient_section(self._body))
        body_lay.addWidget(self._build_lesions_section(self._body))
        body_lay.addWidget(self._build_assoc_section(self._body))
        body_lay.addWidget(self._build_report_section(self._body))
        body_lay.addStretch(1)

        self._scroll.setWidget(self._body)
        shell_lay.addWidget(self._scroll, 1)

        # --- Footer ActionBar ---
        self._footer = QFrame(self._shell)
        self._footer.setObjectName("ActionBar")
        foot_lay = QHBoxLayout(self._footer)
        foot_lay.setContentsMargins(16, 10, 16, 10)
        foot_lay.setSpacing(10)

        left_opts = QVBoxLayout()
        left_opts.setSpacing(2)
        self._auto_ris_chk = QCheckBox("完成後自動注入 RIS Exam 欄", self._footer)
        self._auto_ris_chk.setChecked(bool(self._get_config().get("auto_ris_inject", True)))
        self._auto_ris_chk.stateChanged.connect(self._save_inline_flags)
        left_opts.addWidget(self._auto_ris_chk)

        self._replace_chk = QCheckBox("接收新病灶時取代既有卡片", self._footer)
        self._replace_chk.setChecked(bool(self._get_config().get("replace_on_paste", False)))
        self._replace_chk.stateChanged.connect(self._save_inline_flags)
        left_opts.addWidget(self._replace_chk)
        foot_lay.addLayout(left_opts)
        foot_lay.addStretch(1)

        self._paste_btn = QPushButton("讀取剪貼簿", self._footer)
        self._paste_btn.setProperty("variant", "secondary")
        self._paste_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._paste_btn.clicked.connect(self.read_clipboard_now)
        foot_lay.addWidget(self._paste_btn)

        self._save_odt_btn = QPushButton("另存 ODT", self._footer)
        self._save_odt_btn.setProperty("variant", "secondary")
        self._save_odt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_odt_btn.clicked.connect(self.save_odt_as)
        foot_lay.addWidget(self._save_odt_btn)

        self._finish_btn = QPushButton("完成報告", self._footer)
        self._finish_btn.setProperty("variant", "primary")
        self._finish_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._finish_btn.clicked.connect(self.finish_and_submit)
        foot_lay.addWidget(self._finish_btn)

        shell_lay.addWidget(self._footer)

    def _build_patient_section(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("SectionCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 14)
        lay.setSpacing(10)

        title = QLabel("檢查資訊", card)
        title.setObjectName("SectionCardTitle")
        lay.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)

        self._pid_field = ColorTextField("病歷號", placeholder="e.g. 0291880", parent=card)
        self._name_field = ColorTextField("姓名", placeholder="病人姓名", mono=False, parent=card)
        self._nid_field = ColorTextField(
            "身份證統一編號",
            placeholder="10 碼",
            action_text="與外籍互換",
            on_action=self._swap_id_fields,
            parent=card,
        )
        self._fid_field = ColorTextField("統一證號(外籍)", placeholder="選填", parent=card)
        self._birth_field = ColorTextField("出生日期", placeholder="YYYY-MM-DD", parent=card)
        self._exam_date_field = ColorTextField("攝影日期", placeholder="YYYY-MM-DD", parent=card)
        self._hosp_field = ColorTextField("醫院名稱", mono=False, parent=card)

        rad_wrap = QWidget(card)
        rad_lay = QVBoxLayout(rad_wrap)
        rad_lay.setContentsMargins(0, 0, 0, 0)
        rad_lay.setSpacing(4)
        rad_lbl = QLabel("放射科醫師", rad_wrap)
        rad_lbl.setObjectName("FieldLabel")
        rad_lay.addWidget(rad_lbl)
        self._rad_combo = QComboBox(rad_wrap)
        self._rad_combo.setEditable(True)
        self._rad_combo.addItems(RADIOLOGIST_OPTIONS)
        self._rad_combo.currentTextChanged.connect(lambda _t: self._update_ris_gate_ui())
        rad_lay.addWidget(self._rad_combo)

        self._acc_field = ColorTextField("檢查單號 (Accession)", placeholder="由 RIS 自動帶入", parent=card)
        self._exam_code_field = ColorTextField("醫令代碼", placeholder="選填", parent=card)

        self._pid_field.textChanged.connect(lambda _t: self._refresh_ris_badge_match())

        grid.addWidget(self._pid_field, 0, 0)
        grid.addWidget(self._name_field, 0, 1)
        grid.addWidget(self._nid_field, 1, 0)
        grid.addWidget(self._fid_field, 1, 1)
        grid.addWidget(self._birth_field, 2, 0)
        grid.addWidget(self._exam_date_field, 2, 1)
        grid.addWidget(self._hosp_field, 3, 0)
        grid.addWidget(rad_wrap, 3, 1)
        grid.addWidget(self._acc_field, 4, 0)
        grid.addWidget(self._exam_code_field, 4, 1)
        self._order_label = QLabel(card)
        self._order_label.setTextFormat(Qt.TextFormat.PlainText)
        self._order_label.setWordWrap(True)
        grid.addWidget(self._order_label, 5, 0, 1, 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        return card

    def _build_lesions_section(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("SectionCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 14)
        lay.setSpacing(12)

        title = QLabel("病灶勾選", card)
        title.setObjectName("SectionCardTitle")
        lay.addWidget(title)

        for ftype in FINDING_TYPES:
            sec_title, add_label = _SECTION_META[ftype]
            sec_wrap = QWidget(card)
            sec_lay = QVBoxLayout(sec_wrap)
            sec_lay.setContentsMargins(0, 0, 0, 0)
            sec_lay.setSpacing(8)

            hdr = QHBoxLayout()
            hdr.setSpacing(8)
            bar = QFrame(sec_wrap)
            bar.setObjectName("LesionBar")
            bar.setProperty("lesion", ftype)
            bar.setFixedSize(4, 18)
            hdr.addWidget(bar)

            lbl = QLabel(sec_title, sec_wrap)
            lbl.setObjectName("SectionCardTitle")
            hdr.addWidget(lbl)
            hdr.addStretch(1)

            add_btn = QPushButton(add_label, sec_wrap)
            add_btn.setProperty("variant", "secondary")
            add_btn.setProperty("size", "sm")
            add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            add_btn.clicked.connect(lambda _chk=False, ft=ftype: self.add_finding(ft))
            hdr.addWidget(add_btn)
            self._add_btns[ftype] = add_btn
            sec_lay.addLayout(hdr)

            cards_lay = QVBoxLayout()
            cards_lay.setContentsMargins(0, 0, 0, 0)
            cards_lay.setSpacing(8)
            self._section_layouts[ftype] = cards_lay
            sec_lay.addLayout(cards_lay)
            lay.addWidget(sec_wrap)

        return card

    def _build_assoc_section(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("SectionCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 14)
        lay.setSpacing(8)

        title = QLabel("Associated Findings", card)
        title.setObjectName("SectionCardTitle")
        lay.addWidget(title)

        for item_num, label, has_side in ASSOCIATED_ITEM_LABELS:
            row = QHBoxLayout()
            row.setSpacing(10)
            chk = QCheckBox(label, card)
            chk.stateChanged.connect(lambda _st, n=item_num: self._on_assoc_toggled(n))
            row.addWidget(chk)
            self._assoc_checks[item_num] = chk

            if has_side:
                side_grp = ColorChoiceGroup("", SIDE_OPTIONS_2, mode="single", theme_name=self._theme, parent=card)
                side_grp.changed.connect(self._regenerate_report)
                row.addWidget(side_grp)
                self._assoc_side_groups[item_num] = side_grp

            row.addStretch(1)
            lay.addLayout(row)

            if item_num == 5:
                self._item5_sub_wrap = QWidget(card)
                sub_lay = QHBoxLayout(self._item5_sub_wrap)
                sub_lay.setContentsMargins(24, 0, 0, 4)
                self._item5_detail_group = ColorChoiceGroup(
                    "Specify:", ASSOCIATED_ITEM5_DETAILS, mode="multi", theme_name=self._theme, parent=self._item5_sub_wrap
                )
                self._item5_detail_group.changed.connect(self._regenerate_report)
                sub_lay.addWidget(self._item5_detail_group)
                self._item5_sub_wrap.hide()
                lay.addWidget(self._item5_sub_wrap)

            if item_num == 9:
                self._item9_body_wrap = QWidget(card)
                b_lay = QVBoxLayout(self._item9_body_wrap)
                b_lay.setContentsMargins(24, 0, 0, 0)
                self._others_edit = QPlainTextEdit(self._item9_body_wrap)
                self._others_edit.setObjectName("OthersBox")
                self._others_edit.setPlaceholderText("Describe other findings...")
                self._others_edit.setFixedHeight(64)
                self._others_edit.textChanged.connect(self._regenerate_report)
                b_lay.addWidget(self._others_edit)
                self._item9_body_wrap.hide()
                lay.addWidget(self._item9_body_wrap)

        return card

    def _build_report_section(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("SectionCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 14)
        lay.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title = QLabel("Generated BI-RADS Text Report", card)
        title.setObjectName("SectionCardTitle")
        hdr.addWidget(title)
        hdr.addStretch(1)

        self._reset_report_btn = QPushButton("重設為自動生成", card)
        self._reset_report_btn.setProperty("variant", "link")
        self._reset_report_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_report_btn.clicked.connect(self._reset_report_to_auto)
        self._reset_report_btn.hide()
        hdr.addWidget(self._reset_report_btn)

        self._copy_text_btn = QPushButton("複製文字", card)
        self._copy_text_btn.setProperty("variant", "secondary")
        self._copy_text_btn.setProperty("size", "sm")
        self._copy_text_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_text_btn.clicked.connect(self._copy_report_text_only)
        hdr.addWidget(self._copy_text_btn)
        lay.addLayout(hdr)

        prior_row = QHBoxLayout()
        prior_row.setSpacing(8)
        self._prior_note = QLabel(card)
        self._prior_note.setWordWrap(True)
        self._prior_note.hide()
        prior_row.addWidget(self._prior_note, 1)
        self._edit_prior_btn = QPushButton("編輯比較段", card)
        self._edit_prior_btn.setProperty("variant", "secondary")
        self._edit_prior_btn.setProperty("size", "sm")
        self._edit_prior_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._edit_prior_btn.setEnabled(False)
        self._edit_prior_btn.clicked.connect(self._edit_comparison)
        prior_row.addWidget(self._edit_prior_btn)
        lay.addLayout(prior_row)
        protocol = QHBoxLayout()
        self._exam_side = QComboBox(card)
        for label, side in (("確認攝影側別", ""), ("雙側攝影", "B"), ("右側攝影", "R"), ("左側攝影", "L")):
            self._exam_side.addItem(label, side)
        self._exam_side.activated.connect(self._select_exam_side)
        protocol.addWidget(self._exam_side)
        protocol.addWidget(QLabel("乳房密度", card))
        self._density = density_selector(card)
        self._density.setFixedWidth(200)
        self._density.changed.connect(self._change_density)
        protocol.addWidget(self._density)
        protocol.addStretch()
        lay.addLayout(protocol)
        self._report_edit = QPlainTextEdit(card)
        self._report_edit.setObjectName("ReportBox")
        self._report_edit.setPlaceholderText("於上方新增病灶或關聯徵象後，將自動產生 BI-RADS 英文報告...")
        self._report_edit.setMinimumHeight(180)
        self._report_edit.textChanged.connect(self._on_report_edited_by_user)
        lay.addWidget(self._report_edit)
        return card

    def _apply_defaults_from_config(self) -> None:
        cfg = self._get_config()
        if not self._hosp_field.text():
            self._hosp_field.setText(str(cfg.get("default_hospital") or DEFAULT_HOSPITAL))
        if not self._rad_combo.currentText().strip():
            self._rad_combo.setCurrentText(str(cfg.get("default_radiologist") or DEFAULT_RADIOLOGIST))
        if not self._exam_date_field.text():
            self._exam_date_field.setText(date.today().isoformat())

    def _apply_theme_and_scale(self, theme_name: str, screen_dpr: float) -> None:
        cfg = self._get_config()
        self._theme = "dark" if str(theme_name).lower() == "dark" else "light"
        self._scale_mult = compute_scale_multiplier(cfg.get("ui_scale", "auto"), screen_dpr)
        key = (self._theme, round(self._scale_mult, 3))
        if key != self._applied_qss_key:
            apply_color_palette(self, self._theme)
            self.setStyleSheet(build_color_qss(self._theme, self._scale_mult))
            self._applied_qss_key = key

        t = get_color_theme(self._theme)
        self._theme_btn.setIcon(make_color_icon("sun" if self._theme == "dark" else "moon", t["text_primary"], 15))
        self._settings_btn.setIcon(make_color_icon("settings", t["text_primary"], 15))
        self._stats_btn.setIcon(make_color_icon("chart", t["text_on_accent"], 14))
        self._sync_ris_btn.setIcon(make_color_icon("refresh", t["text_primary"], 13))
        self._save_odt_btn.setIcon(make_color_icon("download", t["text_primary"], 13))
        self._finish_btn.setIcon(make_color_icon("send", t["primary_fg"], 14))
        self._copy_text_btn.setIcon(make_color_icon("copy", t["text_primary"], 13))
        for btn in self._add_btns.values():
            btn.setIcon(make_color_icon("plus", t["accent"], 12))
        for card in self.all_finding_cards():
            card.refresh_theme(self._theme)
        for grp in self._assoc_side_groups.values():
            grp.refresh_theme(self._theme)
        if self._item5_detail_group is not None:
            self._item5_detail_group.refresh_theme(self._theme)
        self._mismatch_banner.refresh_theme(self._theme)
        self._remark_banner.refresh_theme(self._theme)
        self._status_banner.refresh_theme(self._theme)
        self._ris_dot.set_status(str(self._ris_badge.property("tone") or "neutral"), self._theme)

    def _toggle_theme(self) -> None:
        cfg = dict(self._get_config())
        next_theme = "dark" if self._theme == "light" else "light"
        cfg["theme"] = next_theme
        self._persist_config(cfg)
        self._apply_theme_and_scale(next_theme, self._current_dpr())

    def _on_scale_changed(self, text: str) -> None:
        cfg = dict(self._get_config())
        cfg["ui_scale"] = "auto" if text.lower() == "auto" else text
        self._persist_config(cfg)
        self._apply_theme_and_scale(self._theme, self._current_dpr())

    def _save_inline_flags(self) -> None:
        cfg = dict(self._get_config())
        cfg["auto_ris_inject"] = bool(self._auto_ris_chk.isChecked())
        cfg["replace_on_paste"] = bool(self._replace_chk.isChecked())
        self._persist_config(cfg)

    def _persist_config(self, cfg: dict[str, Any]) -> None:
        if self._on_config_changed is not None:
            self._on_config_changed(cfg)
        else:
            save_config(cfg)

    def _current_dpr(self) -> float:
        scr = self.screen() or QGuiApplication.primaryScreen()
        return float(scr.devicePixelRatio()) if scr is not None else 1.0

    def position_and_show(self, avail_rect=None, dpr_override: float | None = None) -> None:
        scr = self.screen() or QGuiApplication.primaryScreen()
        avail = avail_rect or (scr.availableGeometry() if scr is not None else self.geometry())
        dpr = dpr_override or (float(scr.devicePixelRatio()) if scr is not None else 1.0)
        self._apply_theme_and_scale(self._theme, dpr)
        x, y, w, h = compute_qt_clamped_geometry(
            avail.left(),
            avail.top(),
            avail.width(),
            avail.height(),
            int(round(920 * self._scale_mult)),
            int(round(780 * self._scale_mult)),
        )
        self.setGeometry(x, y, w, h)
        self.show()
        self.raise_()
        self.activateWindow()

    def _swap_id_fields(self) -> None:
        a, b = self._nid_field.text(), self._fid_field.text()
        self._nid_field.setText(b)
        self._fid_field.setText(a)

    def _on_assoc_toggled(self, item_num: int) -> None:
        checked = self._assoc_checks[item_num].isChecked()
        if item_num == 5 and self._item5_sub_wrap is not None:
            self._item5_sub_wrap.setVisible(checked)
        if item_num == 9 and self._item9_body_wrap is not None:
            self._item9_body_wrap.setVisible(checked)
        self._regenerate_report()

    def _on_report_edited_by_user(self) -> None:
        if self._suppress_report_dirty:
            return
        self._report_manual_override = True
        self._reset_report_btn.show()

    def _reset_report_to_auto(self) -> None:
        self._report_manual_override = False
        self._reset_report_btn.hide()
        self._regenerate_report()

    def all_finding_cards(self) -> list[FindingCardWidget]:
        cards: list[FindingCardWidget] = []
        for ftype in FINDING_TYPES:
            cards.extend(self._cards_by_type[ftype])
        return cards

    def add_finding(self, ftype: str, data: dict[str, Any] | None = None, *, regen: bool = True) -> FindingCardWidget:
        lst = self._cards_by_type[ftype]
        card = FindingCardWidget(ftype, len(lst) + 1, theme_name=self._theme, parent=self._body)
        card.changed.connect(self._regenerate_report)
        card.deleteRequested.connect(self.delete_finding)
        lst.append(card)
        self._section_layouts[ftype].addWidget(card)
        if data is not None:
            card.load_finding(data)
        if regen:
            self._regenerate_report()
        return card

    def delete_finding(self, card: FindingCardWidget) -> None:
        lst = self._cards_by_type.get(card.ftype, [])
        if card in lst:
            lst.remove(card)
        self._section_layouts[card.ftype].removeWidget(card)
        card.deleteLater()
        for idx, c in enumerate(lst, start=1):
            c.set_index(idx)
        self._regenerate_report()

    def clear_findings(self) -> None:
        for ftype in FINDING_TYPES:
            for card in list(self._cards_by_type[ftype]):
                self._section_layouts[ftype].removeWidget(card)
                card.deleteLater()
            self._cards_by_type[ftype].clear()
        self._regenerate_report()

    def collect_all_findings(self) -> list[dict[str, Any]]:
        return [card.to_finding() for card in self.all_finding_cards()]

    def collect_assoc_data(self) -> dict[str, Any]:
        return {
            "item5-enabled": self._assoc_checks[5].isChecked(),
            "item5-side": self._assoc_side_groups[5].get(),
            "item5-detail": self._item5_detail_group.get() if self._item5_detail_group else None,
            "item6-enabled": self._assoc_checks[6].isChecked(),
            "item6-side": self._assoc_side_groups[6].get(),
            "item7-enabled": self._assoc_checks[7].isChecked(),
            "item7-side": self._assoc_side_groups[7].get(),
            "item8-enabled": self._assoc_checks[8].isChecked(),
            "item8-side": self._assoc_side_groups[8].get(),
            "item9-enabled": self._assoc_checks[9].isChecked(),
            "item9-text": self._others_edit.toPlainText() if self._others_edit else "",
        }

    def collect_patient_info(self) -> dict[str, Any]:
        return {
            "accessionNumber": self._acc_field.text(),
            "patientId": self._pid_field.text(),
            "patientName": self._name_field.text(),
            "nationalId": self._nid_field.text().upper(),
            "foreignId": self._fid_field.text().upper(),
            "birthDate": self._birth_field.text(),
            "examDate": self._exam_date_field.text(),
            "hospital": self._hosp_field.text(),
            "radiologist": self._rad_combo.currentText().strip(),
            "examCode": self._exam_code_field.text(),
        }

    def _invalidate_prior(self):
        self._ris_exam_day = self._first_exam_day = self._exam_anomaly = ""
        self._prior_loader.cancel()
        self._prior_loading = False
        self._prior_verified = None
        self._date_notice = ""
        self._prior_note.setText("")
        self._prior_note.hide()
        self._edit_prior_btn.setEnabled(False)
        self._order_name = ""
        self._mastectomy = ()
        self._density.set_current("c")
        self._exam_side.setCurrentIndex(0)
        self._refresh_odt_route()
        self._comparison = ""
        self._comparison_state = "none"
        self._comparison_rows = ()
        self._applied_prior = None
        self._server_report_loaded = False
        self._current_prior_case = None
        self._prior_clash = ""
        self._imaged_side = ""
        self._side_automatic = False
        self._regenerate_report()

    def _select_exam_side(self):
        self._imaged_side = self._exam_side.currentData()
        self._side_automatic = False
        self._regenerate_report()

    def _settle_side(self, result, *, declined=False) -> str:
        """Take over, change or clear the side by the newest evidence. Returns what to tell the physician."""
        before = self._exam_side.currentData()
        side, self._side_automatic, note = prior_comparison.settle_side(
            before, self._side_automatic, result, declined=declined)
        self._imaged_side = side
        self._exam_side.setCurrentIndex(self._exam_side.findData(side))
        if side != before and before and self._report_manual_override:
            note += "；報告已手動修改，請自行核對開頭句及內文的側別"
        return note

    def _change_density(self, key):
        if not self._report_manual_override:
            self._regenerate_report()
            return
        text = replace_density_in_report(self._report_edit.toPlainText(), self._imaged_side, key)
        if text is None:
            self._set_status("手動報告沒有密度欄，請核對報告。", "warning")
        else:
            self._report_edit.setPlainText(text)

    def _confirm_apply_prior(self, result) -> bool:
        reply = QMessageBox.question(
            self,
            "套用助理備稿比較段",
            f"偵測到既有報告內容、伺服器舊檔或新版助理備稿：\n{result.message}\n\n是否套用此比較段？（僅更新比較段，不改變本次分級）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _apply_comparison_to_editor(self) -> None:
        if not self._report_manual_override:
            self._regenerate_report()
            return
        updated = replace_comparison_in_report(self._report_edit.toPlainText(), self._comparison)
        self._suppress_report_dirty = True
        try:
            self._report_edit.setPlainText(updated)
        finally:
            self._suppress_report_dirty = False

    def _edit_comparison(self) -> None:
        dlg = ComparisonDialog(self._comparison_state, self._comparison_rows, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._comparison_state = dlg.state
            self._comparison_rows = dlg.rows
            self._comparison = dlg.block()
            self._apply_comparison_to_editor()

    def _mark_reading(self, result, used) -> None:
        """Record the case under the draft version that is really in the report, 0 for none."""
        if not result.ready or not result.case_key:
            return
        # Progress belongs to the exam day the draft was looked up and published under
        # (RIS), never to the date in the field, which may be the left workstation's.
        exam_day = self._prior_loader.exam.strip()
        if exam_day:
            revision = used[1] if used and used[0] == result.case_key else 0
            self._current_prior_case = (result.case_key, exam_day, revision)
            self._handoff_recorder.mark(*self._current_prior_case, "reading")

    def _apply_prior(self, result):
        self._prior_loading = False
        notice, self._date_notice = self._date_notice, ""
        if self._exam_anomaly:  # whatever the shared folder says about the second day
            result = prior_comparison.Lookup(self._exam_anomaly, verified=False, exam_conflict=True)
        self._prior_clash = exam_day.DAY_CLASH if result.exam_conflict else ""
        self._edit_prior_btn.setEnabled(True)
        before = self._prior_verified if self._prior_verified is not None and self._prior_verified.block else None
        action = prior_comparison.decide(
            self._applied_prior,
            result,
            doctor_text=self._report_manual_override,
            server_report=self._server_report_loaded,
        )
        # Before a question may stay open: the physician has the case, with the version in use so far.
        self._mark_reading(result, result.token if action == "apply" else self._applied_prior)
        # The text is applied once per version, but the side is looked at every time: its evidence
        # may have changed under the same version, and it must not outlive a draft that was declined.
        declined = action == "ask" and not self._confirm_apply_prior(result)
        side_note = self._settle_side(result, declined=declined)
        doubt, reference = "", result.reference
        if declined:
            message = outcome = "保留現有報告，請確認比較段"
        elif not result.verified and before is not None:
            # Reading the same case again failed, or its exam day is in doubt. The draft that was read
            # before stays, but it must not look checked
            message = outcome = self._still_unchecked(result)
            reference = before.reference
        else:
            message, outcome = result.message, self._draft_outcome(result, before)
            if before is not None:
                doubt = prior_comparison.unsupported(self._applied_prior, result)
        if result.verified and not declined and (result.block or before is None):
            self._prior_verified = result
        # Screen-only reference (OP site, surgery, mass, note); never mixed into formal output.
        ref_line = f"畫面參考（不寫入報告）：{reference}" if reference else ""
        self._prior_note.setText("　".join(filter(None, [message, doubt, side_note, ref_line])))
        if notice or result.exam_conflict:
            self._set_status(notice + outcome.rstrip("。") + "。", "warning")
        self._prior_note.show()
        if action == "skip" or declined:
            self._regenerate_report()
            return
        self._comparison = result.block
        self._comparison_state = result.state
        self._comparison_rows = tuple(result.rows)
        self._applied_prior = result.token
        self._mark_reading(result, result.token)
        self._mastectomy = result.mastectomy
        if result.block:
            self._apply_comparison_to_editor()
        else:  # nothing to put in: a comparison written by hand stays
            self._regenerate_report()

    @staticmethod
    def _draft_outcome(result, before=None) -> str:
        if not result.verified or not result.block or before is None:
            return result.message
        return "助理備稿已保留" if result.token == before.token else "助理備稿已更新，請重新核對"

    @staticmethod
    def _still_unchecked(result) -> str:
        why = result.message.rstrip("。") if result.exam_conflict else "無法重新核對助理資料"
        if not result.exam_conflict and not result.unread:
            why += f"（{result.message}）"
        return f"{why}，保留先前讀到的備稿，請人工核對"

    def _regenerate_report(self) -> None:
        self._refresh_odt_route()
        if self._report_manual_override:
            return
        text = generate_birads_report(self.collect_all_findings(), self.collect_assoc_data(),
                                      imaged_side=self._imaged_side)
        if text:
            header = report_header(self._order_name, self._imaged_side, self._comparison,
                                   self._density.current(), self._mastectomy)
            text = header + "\n" + text
        self._suppress_report_dirty = True
        try:
            self._report_edit.setPlainText(text)
        finally:
            self._suppress_report_dirty = False

    def _set_status(self, msg: str, tone: str = "success") -> None:
        self._date_notice = ""  # a newer message must not be replaced by the older notice
        self._status_banner.set_message(msg, tone=tone)

    def _set_ris_remark(self, remark: str) -> None:
        text = str(remark or "").strip()
        self._ris_remark = text
        if text:
            self._remark_banner.set_message(f"RIS 放射師備註 (Remark)：{text}", tone="warning")
        else:
            self._remark_banner.set_message("")

    def _clear_patient_and_report_for_new_case(self) -> None:
        cfg = self._get_config()
        self._form_order = None
        self._invalidate_prior()
        self.clear_findings()
        for item_num, chk in self._assoc_checks.items():
            chk.setChecked(False)
            if item_num in self._assoc_side_groups:
                self._assoc_side_groups[item_num].clear()
        if self._item5_detail_group:
            self._item5_detail_group.clear()
        if self._others_edit:
            self._others_edit.clear()
        self._pid_field.setText("")
        self._name_field.setText("")
        self._nid_field.setText("")
        self._fid_field.setText("")
        self._birth_field.setText("")
        self._exam_date_field.setText(date.today().isoformat())
        self._hosp_field.setText(str(cfg.get("default_hospital") or DEFAULT_HOSPITAL))
        self._rad_combo.setCurrentText(str(cfg.get("default_radiologist") or DEFAULT_RADIOLOGIST))
        self._acc_field.setText("")
        self._exam_code_field.setText("")
        self._set_ris_remark("")
        self._report_manual_override = False
        self._reset_report_btn.hide()
        self._regenerate_report()

    def clear_form(self) -> None:
        self._clear_patient_and_report_for_new_case()
        self._clear_pending_payload()
        self._set_status("已清空表單。", "success")

    def restore_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        src = state.get("source") or {}
        rev = state.get("review") or {}

        self.clear_findings()
        if src.get("accessionNumber"):
            self._acc_field.setText(str(src["accessionNumber"]))
        if src.get("patientId"):
            self._pid_field.setText(str(src["patientId"]))
        if src.get("patientName"):
            self._name_field.setText(str(src["patientName"]))
        if src.get("nationalId"):
            self._nid_field.setText(str(src["nationalId"]))
        if src.get("foreignId"):
            self._fid_field.setText(str(src["foreignId"]))
        if src.get("birthDate"):
            self._birth_field.setText(str(src["birthDate"]))
        if src.get("examDate"):
            self._exam_date_field.setText(str(src["examDate"]))
        if "hospital" in src:
            self._hosp_field.setText(str(src.get("hospital") or ""))
        if src.get("radiologist"):
            self._rad_combo.setCurrentText(str(src["radiologist"]))

        fd = src.get("formData") or {}
        findings = src.get("findings") or fd.get("findings") or []
        for f in findings:
            ftype = f.get("type")
            if ftype in FINDING_TYPES:
                self.add_finding(ftype, f, regen=False)

        for item_num in (5, 6, 7, 8):
            enabled = bool(fd.get(f"item{item_num}-enabled"))
            self._assoc_checks[item_num].setChecked(enabled)
            if enabled and fd.get(f"item{item_num}-side"):
                self._assoc_side_groups[item_num].set(fd.get(f"item{item_num}-side"))
        if fd.get("item5-detail") and self._item5_detail_group:
            self._item5_detail_group.set(fd.get("item5-detail"))
        if fd.get("item9-enabled"):
            self._assoc_checks[9].setChecked(True)
            if self._others_edit:
                self._others_edit.setPlainText(str(fd.get("item9-text") or ""))

        if rev.get("textReport"):
            auto_txt = generate_birads_report(self.collect_all_findings(), self.collect_assoc_data())
            saved_txt = str(rev["textReport"])
            self._suppress_report_dirty = True
            try:
                self._report_edit.setPlainText(saved_txt)
            finally:
                self._suppress_report_dirty = False
            self._report_manual_override = saved_txt != auto_txt
            self._reset_report_btn.setVisible(self._report_manual_override)
        else:
            self._report_manual_override = False
            self._reset_report_btn.hide()
            self._regenerate_report()

        self._update_ris_gate_ui()
        self._refresh_ris_badge_match()

    # --- RIS Sync & Gate ---
    def _refresh_odt_route(self) -> bool:
        eligible = odt_eligible(self._order_name, bool(self.all_finding_cards()))
        route = "上傳 ODT" if eligible else "不送 ODT"
        self._order_label.setText(f"醫囑名稱　{self._order_name or '未取得'}　｜　{route}")
        self._save_odt_btn.setEnabled(eligible)
        self._finish_btn.setText("完成並上傳 ODT" if eligible else "完成報告（不送 ODT）")
        return eligible

    def _check_order(self, demo: dict[str, Any]) -> bool:
        matches = (demo.get("ok") and self._pid_field.text().strip() and self._acc_field.text().strip()
                   and self._order_state(demo) == handoff_progress.SAME)
        name = str(demo.get("orderName") or "").strip() if matches else ""
        if name != self._order_name:
            self._order_name = name
            self._regenerate_report()
        return self._refresh_odt_route()

    def _order_state(self, demo: dict[str, Any]) -> str:
        """Whether RIS shows the order this form is about: handoff_progress.SAME, UNSURE, OTHER, CLASH."""
        now, bound = handoff_progress.order_of(demo), self._form_order
        pid, acc = self._pid_field.text().strip(), self._acc_field.text().strip()
        normal = mammo_ris_inject.normalize_pid
        known = [bound] if bound else []
        if not bound or normal(pid) != normal(bound["pid"]) or (
                acc not in (bound["acc"], bound["image"], bound["shown"])):
            known.append(handoff_progress.typed_order(pid, acc))  # typed by hand or loaded from a file
        found = {handoff_progress.compare_orders(one, now) for one in known}
        for state in (handoff_progress.CLASH, handoff_progress.OTHER, handoff_progress.UNSURE):
            if state in found:
                return state
        # Also without proof: the same order never has a second exam day
        day = mammo_ris_inject.normalize_ris_date(demo.get("examDate"))
        if day and self._first_exam_day and day != self._first_exam_day:
            return handoff_progress.CLASH
        return handoff_progress.SAME

    def _show_day_clash(self, demo: dict[str, Any]) -> str:
        """RIS gives the order of this form another exam day. The form stays as it is, but nothing on
        it may look checked, and nothing is written until RIS shows the first day again."""
        first = self._first_exam_day or (self._form_order or {}).get("exam", "")
        day = mammo_ris_inject.normalize_ris_date(demo.get("examDate"))
        self._prior_clash = exam_day.DAY_CLASH
        self._exam_anomaly = f"{exam_day.DAY_CLASH}RIS 檢查日期由 {first} 變為 {day}。"
        found = prior_comparison.Lookup(self._exam_anomaly, verified=False, exam_conflict=True)
        kept = self._prior_verified is not None and self._prior_verified.block
        self._prior_note.setText(self._still_unchecked(found) if kept else found.message)
        self._prior_note.show()
        return self._exam_anomaly

    def _update_ris_gate_ui(self) -> bool:
        allowed = is_radiologist_allowed(self._rad_combo.currentText())
        self._auto_ris_chk.setEnabled(allowed)
        if not allowed:
            self._auto_ris_chk.setToolTip(f"RIS 自動注入僅限 {', '.join(RIS_ALLOWED_RADIOLOGISTS)} 醫師")
        else:
            self._auto_ris_chk.setToolTip("")
        return allowed

    def _refresh_ris_badge_match(self) -> None:
        ris_pid = self._last_ris_pid
        form_pid = self._pid_field.text()
        if not ris_pid:
            return
        if not form_pid:
            self._set_ris_badge("warning", f"RIS 病歷號：{ris_pid}（表單空白）")
        elif mammo_ris_inject.normalize_pid(ris_pid) == mammo_ris_inject.normalize_pid(form_pid):
            acc_txt = f" · {self._last_ris_acc}" if self._last_ris_acc else ""
            self._set_ris_badge("success", f"RIS 相符 · {ris_pid}{acc_txt}")
        else:
            self._set_ris_badge("danger", f"RIS 不符（RIS {ris_pid} ≠ 表單 {form_pid}）")

    def _set_ris_badge(self, tone: str, text: str) -> None:
        self._ris_dot.set_status(tone, self._theme)
        self._ris_badge.setText(text)
        self._ris_badge.set_tone(tone)

    def poll_ris_status_light(self) -> None:
        """Periodic light refresh when window is visible and radiologist is allowed."""
        if not self.isVisible() or not self._update_ris_gate_ui():
            return
        demo = self._read_ris_demographics()
        self._check_order(demo)
        if not demo.get("ok"):
            self._last_ris_pid = ""
            self._last_ris_acc = ""
            self._set_ris_badge("neutral", "RIS 未連線" if not demo.get("bridgeRunning") else str(demo.get("message") or "RIS 狀態異常"))
            return
        self._last_ris_pid = str(demo.get("patientId") or "").strip()
        self._last_ris_acc = str(demo.get("accessionNo") or "").strip()
        if not self._last_ris_pid:
            self._set_ris_badge("warning", "RIS 已連線（未開啟病人）")
        else:
            self._refresh_ris_badge_match()
            form_pid = self._pid_field.text()
            if demo.get("demographicsComplete") and (
                not form_pid
                or mammo_ris_inject.normalize_pid(form_pid) == mammo_ris_inject.normalize_pid(self._last_ris_pid)
            ):
                self._set_ris_remark(str(demo.get("remark") or "").strip())

    def apply_ris_demographics(self, demo: dict[str, Any], *, force_overwrite_patient: bool = False) -> bool:
        """Apply RIS demographics dict to form; clears old findings if patient or order changed.

        A reading that neither proves the form's own order nor another one changes nothing next to
        content (self._held says why).
        """
        self._held = ""
        if not demo.get("ok"):
            self._last_ris_pid = ""
            self._last_ris_acc = ""
            self._set_ris_badge("neutral", str(demo.get("message") or "RIS 未連線"))
            return False

        ris_pid = str(demo.get("patientId") or "").strip()
        ris_acc = str(demo.get("accessionNo") or "").strip()
        self._last_ris_pid = ris_pid
        self._last_ris_acc = ris_acc

        if not ris_pid:
            self._set_ris_badge("warning", "RIS 已連線（未開啟病人）")
            return False

        state, now = self._order_state(demo), handoff_progress.order_of(demo)
        if state == handoff_progress.CLASH or (state == handoff_progress.UNSURE and self.has_structured_report()):
            self._held = self._show_day_clash(demo) if state == handoff_progress.CLASH else (
                "RIS 目前無法確認是哪一張檢單，表單與報告維持原檢單，未更新。請在 RIS 重新點選檢單後再同步。")
            self._set_status(self._held, "danger" if state == handoff_progress.CLASH else "warning")
            self._set_ris_badge("danger", "RIS 檢單與表單無法核對")
            return False
        patient_changed = state != handoff_progress.SAME
        if patient_changed:
            self._clear_patient_and_report_for_new_case()

        # The proven identity of this form stays when the same order just could not be proven again.
        proven = self._form_order if self._form_order and self._form_order["proven"] and not now["proven"] else None
        first_day = self._first_exam_day  # the fields below may show the order's other accession from now on
        if proven is None:
            self._form_order = now
            self._pid_field.setText(ris_pid)
            if ris_acc:
                self._acc_field.setText(ris_acc)
        if demo.get("patientName"):
            self._name_field.setText(str(demo["patientName"]))
        if demo.get("nationalId"):
            self._nid_field.setText(str(demo["nationalId"]))
        if demo.get("birthDate"):
            self._birth_field.setText(str(demo["birthDate"]))
        if demo.get("examDate"):
            self._exam_date_field.setText(str(demo["examDate"]))
        if demo.get("examCode") is not None:
            code = str(demo.get("examCode") or "").strip()
            if code:
                self._exam_code_field.setText(code)
                cfg = self._get_config()
                self._hosp_field.setText(
                    resolve_hospital_for_exam_code(code, str(cfg.get("default_hospital") or DEFAULT_HOSPITAL))
                )
        if demo.get("doctorName"):
            matched = match_radiologist_option(str(demo["doctorName"]))
            if matched:
                self._rad_combo.setCurrentText(matched)
        self._set_ris_remark(str(demo.get("remark") or "").strip())
        self._check_order(demo)
        self._ris_exam_day = mammo_ris_inject.normalize_ris_date(demo.get("examDate"))
        self._first_exam_day = first_day or self._ris_exam_day
        self._exam_anomaly = ""
        self._prior_loading = True
        if proven is not None:
            self._prior_loader.load(proven["pid"], proven["acc"], proven["exam"], proven["image"], True)
        else:
            self._prior_loader.load(ris_pid, mammo_ris_inject.order_accession(demo), str(demo.get("examDate") or ""),
                                    str(demo.get("imageAccession") or ""), bool(demo.get("screenAccession")))

        self._update_ris_gate_ui()
        self._refresh_ris_badge_match()
        return patient_changed

    def has_structured_report(self) -> bool:
        return bool(self._pending_payload or self.all_finding_cards()
                    or any(chk.isChecked() for chk in self._assoc_checks.values())
                    or self._report_edit.toPlainText().strip())

    def sync_from_ris(self, *, load_server_if_new: bool = False) -> dict[str, Any]:
        demo = self._read_ris_demographics()
        if not demo.get("ok"):
            self._set_ris_badge("neutral", str(demo.get("message") or "RIS 未連線"))
            self._set_status(str(demo.get("message") or "無法讀取 RIS"), "warning")
            return demo

        patient_changed = self.apply_ris_demographics(demo)
        if self._held:
            return demo  # said already; nothing was taken over
        if demo.get("needsRisRestartForIdDob"):
            self._set_status(str(demo.get("message")), "warning")
        elif demo.get("demographicsComplete"):
            self._set_status(f"已從 RIS 帶入病人資料（{demo.get('patientId')}）。", "success")
        else:
            self._set_status(str(demo.get("message") or "僅讀取到部分 RIS 資料"), "warning")

        if load_server_if_new and (patient_changed or not self.all_finding_cards()):
            acc = self._acc_field.text()
            pid = self._pid_field.text()
            if acc and pid:
                self.load_existing_from_server(silent_404=True)
        return demo

    def load_existing_from_server(self, *, silent_404: bool = False) -> bool:
        acc = self._acc_field.text()
        pid = self._pid_field.text()
        if not acc or not pid:
            if not silent_404:
                self._set_status("請先確認檢查單號與病歷號，才能從伺服器載入舊檔。", "warning")
            return False
        url = str(self._get_config().get("report_api_url") or DEFAULT_REPORT_API_URL)
        # Preserve RIS-sourced fresh demographics (name/id/dob) over older state if present
        cur = self.collect_patient_info()
        state = self._load_report(url, acc, pid)
        if state is None:
            if not silent_404:
                self._set_status(f"伺服器尚無 {acc}_{pid}.json 的舊檔。", "warning")
            return False
        self._server_report_loaded = True
        self.restore_state(state)
        if cur.get("patientName"):
            self._name_field.setText(cur["patientName"])
        if cur.get("nationalId"):
            self._nid_field.setText(cur["nationalId"])
        if cur.get("birthDate"):
            self._birth_field.setText(cur["birthDate"])
        if cur.get("radiologist"):
            self._rad_combo.setCurrentText(cur["radiologist"])
        if cur.get("examCode"):
            self._exam_code_field.setText(cur["examCode"])
            cfg = self._get_config()
            self._hosp_field.setText(
                resolve_hospital_for_exam_code(cur["examCode"], str(cfg.get("default_hospital") or DEFAULT_HOSPITAL))
            )
        self._set_status(f"已載入伺服器報告：{acc}_{pid}.json", "success")
        return True

    # --- Workstation Clipboard Payload Handling ---
    def payload_state(self, key: str) -> dict[str, str]:
        """"applied", "mismatch" (held back, see the banner), "dropped" or "unknown", and the RIS patient
        at that time. Called on COM threads too."""
        return self._payload_states.get(key) or {"status": "unknown"}

    def _note_payload(self, raw_text: str, meta: dict[str, Any], status: str) -> None:
        key = payload_key(meta, raw_text)
        self._payload_states[key] = {"status": status, "risPid": self._last_ris_pid or self._pid_field.text()}
        self._payload_states.move_to_end(key)
        while len(self._payload_states) > _REMEMBERED_PAYLOADS:
            self._payload_states.popitem(last=False)

    def _hold_back(self, raw_text: str, meta: dict[str, Any]) -> None:
        """These findings wait for the physician; others that did are given up."""
        self._drop_pending(but=payload_key(meta, raw_text))
        self._pending_payload = {"raw": raw_text, "meta": meta}
        self._note_payload(raw_text, meta, "mismatch")

    def _drop_pending(self, but: str = "") -> None:
        pending, self._pending_payload = self._pending_payload, None
        if pending is not None and payload_key(pending["meta"], pending["raw"]) != but:
            self._note_payload(pending["raw"], pending["meta"], "dropped")

    def _clear_pending_payload(self) -> None:
        self._drop_pending()
        self._mismatch_banner.set_message("")

    def _resync_and_apply_pending(self) -> None:
        pending = self._pending_payload
        if not pending:
            return
        demo = self._read_ris_demographics()
        if demo.get("ok") and demo.get("patientId"):
            self.apply_ris_demographics(demo)
            if self._held:
                self._hold_payload(pending["raw"], pending["meta"])
                return
            self.apply_workstation_payload(pending["raw"], sync_ris=False, force=False)
        else:
            self._set_status("RIS 仍未讀取到相符病歷號，請確認 RIS 畫面或改按「仍強制套用」。", "warning")

    def _hold_payload(self, raw_text: str, meta: dict[str, Any]) -> None:
        """New findings may be about the order RIS is moving to: not into the form of another one."""
        self._hold_back(raw_text, meta)
        self._mismatch_banner.set_message(f"{self._held}左側病灶尚未套用。", tone="danger")

    def _force_apply_pending(self) -> None:
        pending = self._pending_payload
        if not pending:
            return
        self.apply_workstation_payload(pending["raw"], sync_ris=False, force=True)

    def read_clipboard_now(self) -> bool:
        try:
            txt = self._read_clipboard()
        except Exception as exc:
            self._set_status(f"讀取剪貼簿失敗：{exc}", "danger")
            return False
        meta = decode_payload_meta(txt)
        if not meta or not meta.get("findings"):
            self._set_status("剪貼簿目前沒有 Mammo Soon 工作站病灶資料。", "warning")
            return False
        return self.apply_workstation_payload(txt, sync_ris=True, force=False)

    def apply_workstation_payload(
        self,
        raw_text: str,
        *,
        sync_ris: bool = True,
        force: bool = False,
    ) -> bool:
        """Apply MAMMO_HELPER_V1 payload from Left Workstation with RIS PID verification."""
        meta = decode_payload_meta(raw_text)
        if not meta or not meta.get("findings"):
            return False

        demo: dict[str, Any] = {}
        if sync_ris:
            demo = self._read_ris_demographics()
            ris_pid = str(demo.get("patientId") or "").strip() if demo.get("ok") else ""
        else:
            ris_pid = self._last_ris_pid

        cands = [str(c).strip() for c in (meta.get("pidCandidates") or []) if str(c).strip()]
        target_pid = ris_pid or self._pid_field.text()

        if not force and cands and target_pid:
            t_norm = mammo_ris_inject.normalize_pid(target_pid)
            if not any(mammo_ris_inject.normalize_pid(c) == t_norm for c in cands):
                self._hold_back(raw_text, meta)
                self._mismatch_banner.set_message(
                    f"病歷號不符，已攔截套用！左側 PACS：{cands[0]} ／ 目前 RIS／表單：{target_pid}。"
                    "若剛在 RIS 切換病人，請點「重新同步 RIS 並套用」。",
                    tone="danger",
                )
                self._set_ris_badge("danger", f"已攔截（PACS {cands[0]} ≠ {target_pid}）")
                return False

        # Safe to apply: sync RIS demographics first (clears stale findings if patient changed)
        if sync_ris and demo.get("ok") and demo.get("patientId"):
            self.apply_ris_demographics(demo)
            if self._held:
                self._hold_payload(raw_text, meta)
                return False
        elif not self._pid_field.text() and cands:
            self._pid_field.setText(cands[0])

        if meta.get("studyDate"):
            self._exam_date_field.setText(str(meta["studyDate"]))

        if self._replace_chk.isChecked():
            self.clear_findings()

        for f in meta["findings"]:
            ftype = f.get("type")
            if ftype in FINDING_TYPES:
                self.add_finding(ftype, normalize_finding(f), regen=False)

        self._note_payload(raw_text, meta, "applied")
        self._report_manual_override = False
        self._reset_report_btn.hide()
        self._regenerate_report()
        self._drop_pending(but=payload_key(meta, raw_text))
        self._mismatch_banner.set_message("")

        n = len(meta["findings"])
        pid_note = f" · PID {self._pid_field.text()}" if self._pid_field.text() else ""
        applied = f"已套用左側工作站 {n} 筆病灶{pid_note}。"
        study_day = mammo_ris_inject.normalize_ris_date(str(meta.get("studyDate") or ""))
        if study_day and self._ris_exam_day and study_day != self._ris_exam_day:
            notice = (
                f"{applied}左機影像日期 {study_day} 與 RIS 檢查日期 {self._ris_exam_day} 不同，請確認攝影日期；"
            )
            if self._prior_loading:
                self._set_status(notice + "正在核對助理備稿。", "warning")
                self._date_notice = notice
            else:
                draft = "助理備稿已保留。" if self._comparison else "目前沒有助理備稿。"
                self._set_status(notice + draft, "warning")
        else:
            self._set_status(applied, "success")
        return True

    # --- Validation, ODT Export, Upload & RIS Inject ---
    def _validate_before_output(self, *, require_pid: bool = True) -> bool:
        if require_pid and self._prior_loading:
            self._set_status("正在核對助理備稿，請等預覽更新後再確認。", "warning")
            return False
        for card in self.all_finding_cards():
            card.set_error(False)

        findings = self.collect_all_findings()
        errors = validate_all_findings(findings)
        if errors:
            all_cards = self.all_finding_cards()
            msgs = []
            for idx, label, missing in errors:
                if 0 <= idx < len(all_cards):
                    all_cards[idx].set_error(True)
                msgs.append(f"{label}: {', '.join(missing)}")
            self._set_status("病灶欄位未填齊：" + " | ".join(msgs), "danger")
            return False

        report_txt = self._report_edit.toPlainText().strip()
        if not report_txt:
            self._set_status("尚未產生報告內容，請先新增病灶或勾選關聯徵象。", "danger")
            return False

        if require_pid and not self._pid_field.text():
            self._set_status("請填入病歷號後再儲存上傳或注入 RIS。", "danger")
            return False
        return True

    def _build_odt_from_form(self) -> bytes:
        pinfo = self.collect_patient_info()
        findings = self.collect_all_findings()
        assoc = self.collect_assoc_data()
        form_data = build_form_data(findings, assoc, pinfo["birthDate"], pinfo["examDate"])
        comp = comparison_from_report(self._report_edit.toPlainText())
        return generate_odt_bytes(findings, form_data, pinfo, comparison=comp)

    def save_odt_as(self) -> Path | None:
        """Save generated ODT locally via file dialog without modifying server/stats."""
        if not self._validate_before_output(require_pid=False):
            return None
        if not self._check_order(self._read_ris_demographics()):
            self._set_status("醫囑名稱或可疑病灶條件不符，未產生 ODT。", "warning")
            return None
        pinfo = self.collect_patient_info()
        default_name = build_local_save_filename(pinfo["patientId"], pinfo["examDate"])
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "另存 ODT 結構化報告",
            default_name,
            "OpenDocument Text (*.odt);;All Files (*)",
        )
        if not chosen:
            return None
        out_path = Path(chosen)
        try:
            odt_bytes = self._build_odt_from_form()
            out_path.write_bytes(odt_bytes)
        except Exception as exc:
            self._set_status(f"另存 ODT 失敗：{exc}", "danger")
            return None
        self._set_status(f"已另存 ODT：{out_path.name}", "success")
        return out_path

    def _copy_report_text_only(self) -> None:
        text = self._report_edit.toPlainText().strip()
        if not text:
            self._set_status("目前沒有報告文字可複製。", "warning")
            return
        self._copy_text_safe(text)
        self._set_status("已複製 BI-RADS 報告文字到剪貼簿。", "success")

    def _copy_text_safe(self, text: str) -> None:
        try:
            self._write_clipboard(text)
        except Exception:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(text)

    def _other_order(self, demo: dict[str, Any]) -> str:
        """Why the form is not provably about the order RIS shows now, or "". Before any claim."""
        now = handoff_progress.order_of(demo)
        if now is None:
            return ""  # no answer at all: _claim_ris asks about that
        state = self._order_state(demo)
        if state == handoff_progress.CLASH or self._prior_clash:
            return "未注入：" + (self._exam_anomaly or exam_day.DAY_CLASH)
        if state != handoff_progress.SAME:
            return f"RIS 目前檢單 {now['acc'] or '（無法確認）'} 與表單不同，未注入，請重新同步 RIS 後核對報告"
        return ""  # the same order, but perhaps without proof: _claim_ris asks about that

    def _claim_ris(self, loader, shown, demo, parent=None) -> bool:
        """Freeze the assistant's automatic temp-save before writing; ask when one may be running.

        `shown` is the (case key, exam day, revision) of the published draft in use, if any. `demo`
        is what RIS shows right now: that is the case being written, whatever was loaded before.
        The claim, the fingerprint of the staged text, the write and "sent" are all about that one
        case. A draft of another one in the report is no question: it stops here.
        """
        case = handoff_progress.ris_case(demo)
        self._claimed_case, self._claimed_order = None, None
        if case is None:
            problem = handoff_progress.claim("", "")
        else:
            identity = (case.key, case.exam)
            if shown and tuple(shown[:2]) != identity:
                QMessageBox.warning(parent or self, "檢單不一致", handoff_progress.MOVED
                                    + "報告內已帶入另一張檢單的助理備稿，未注入。請重新同步 RIS 後核對報告。")
                return False
            order = demo["verifiedOrder"]
            alias = sync.Case.identify(order["pid"], order["image"], order["exam"]) if order["image"] else case
            moved = bool(loader.expected) and (loader.expected, loader.exam) not in (identity, (alias.key, alias.exam))
            problem = handoff_progress.claim(*identity, shown[2] if shown else 0, screen=True,
                                             **({"alias": alias} if order["image"] else {}))
            if problem.startswith(exam_day.DAY_CLASH):
                QMessageBox.warning(parent or self, "檢查日不一致", problem + "未注入。")
                return False
            self._claimed_case, self._claimed_order = (*identity, shown[2] if shown else 0), dict(order)
            if moved and handoff_progress.is_physician():
                problem = handoff_progress.MOVED + problem
        if not problem:
            return True
        buttons = QMessageBox.StandardButton
        return QMessageBox.question(
            parent or self, "助理暫存尚未確認",
            f"{problem}\n請先在 RIS 核對這張檢單的內容與狀態。是否仍要注入 RIS？",
            buttons.Yes | buttons.No, buttons.No) == buttons.Yes

    @staticmethod
    def _staged_edit_text(res_dict: dict[str, Any]) -> str:
        """Exactly what "replace_staged" is going to keep and to remove, line by line."""
        def listed(name):
            return "\n".join(f"　{line.strip()}" for line in res_dict.get(name) or []) or "　（無）"

        return (f"RIS 的 Exam 欄（{int(res_dict.get('existingLen') or 0)} 字）可能有助理暫存或人工輸入的內容，"
                "無法確認沒有人在 RIS 修改過，不會自動取代。請先在 RIS 核對。\n\n"
                "選「移除暫存範本，保留上方其他文字」時：\n"
                f"保留在正式報告上方的文字：\n{listed('keptLines')}\n"
                f"移除的文字（另含兩句預設陰性範本）：\n{listed('removedLines')}\n"
                "選「整欄取代」會移除全部文字。\n\n")

    def _prompt_anchor_not_found(self, res_dict: dict[str, Any]) -> str | None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("RIS Exam 欄已有內容")
        box.setTextFormat(Qt.TextFormat.PlainText)  # it quotes what stands in RIS
        has_line1 = bool(res_dict.get("hasLine1"))
        existing_len = int(res_dict.get("existingLen") or 0)
        edited = bool(res_dict.get("stagedEdited"))
        box.setText((self._staged_edit_text(res_dict) if edited else
                     f"RIS 的 Exam 欄已有 {existing_len} 字內容，且未偵測到完整的預設兩句陰性範本。\n")
                    + "請選擇如何寫入本次結構化報告：")
        btn_line1 = None
        if has_line1:
            btn_line1 = box.addButton("移除暫存範本，保留上方其他文字" if edited else "從第一句往下替換",
                                      QMessageBox.ButtonRole.AcceptRole)
        btn_replace = box.addButton("整欄取代", QMessageBox.ButtonRole.DestructiveRole)
        btn_append = box.addButton("接在原內容後面", QMessageBox.ButtonRole.ActionRole)
        box.addButton("取消注入", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if btn_line1 is not None and clicked is btn_line1:
            return "replace_staged" if edited else "replace_from_line1"
        if clicked is btn_replace:
            return "replace_all"
        if clicked is btn_append:
            return "append"
        return None

    ask_screen = None  # asks the workstation whose images it shows: LeftQuestion for a chart number

    def _write_despite_screen(self, question) -> bool:
        """Asks only when the workstation certainly shows another patient."""
        from app.left_pc import SCREEN_ANSWER_S, SCREEN_MISMATCH, screen_verdict

        if screen_verdict(question.wait(SCREEN_ANSWER_S)) != "mismatch":
            return True
        reply = QMessageBox.question(
            self, "左機畫面是其他病人", SCREEN_MISMATCH + "\n\n仍要把這份報告寫入 RIS 嗎？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def finish_and_submit(self) -> bool:
        """Submit to RIS independently of the order-specific ODT upload."""
        if not self._validate_before_output(require_pid=True):
            return False

        pinfo = self.collect_patient_info()
        findings = self.collect_all_findings()
        assoc = self.collect_assoc_data()
        previous = self._order_name
        now = self._read_ris_demographics()
        send_odt = self._check_order(now)
        if previous != self._order_name:
            self._set_status(self._other_order(now) or "醫囑名稱已變更，請重新確認檢查方式及報告。", "warning")
            return False
        report_txt = self._report_edit.toPlainText().strip()

        # 1. Copy text to clipboard
        self._copy_text_safe(report_txt)

        # Re-read the active RIS order. Never authorize an upload from cached form data.
        upload_res = None
        if send_odt:
            form_data = build_form_data(findings, assoc, pinfo["birthDate"], pinfo["examDate"])
            try:
                comp = comparison_from_report(report_txt)
                odt_bytes = generate_odt_bytes(findings, form_data, pinfo, comparison=comp)
            except Exception as exc:
                self._set_status(f"產生 ODT 失敗：{exc}", "danger")
                return False
            api_url = str(self._get_config().get("report_api_url") or DEFAULT_REPORT_API_URL)
            upload_res = self._upload_report(api_url, odt_bytes, pinfo, findings, form_data, report_txt)

        # 4. Record unique patient in local SQLite stats (positive unless zero findings & zero assoc)
        is_positive = bool(findings) or any(
            bool(assoc.get(f"item{i}-enabled")) for i in (5, 6, 7, 8, 9)
        )
        self._stats.record_save(
            pinfo["patientId"],
            accession_no=pinfo["accessionNumber"],
            exam_date=pinfo["examDate"],
            category="0",
            is_positive=is_positive,
            finding_count=len(findings),
            radiologist=pinfo["radiologist"],
        )
        self._refresh_stats_pill()

        # 5. Inject into RIS Exam box if radiologist allowed & checkbox enabled
        screen = self.ask_screen(pinfo["patientId"]) if self.ask_screen is not None else None
        ris_msg = ""
        ris_tone = "success"
        injected = unconfirmed = False
        inject = self._update_ris_gate_ui() and self._auto_ris_chk.isChecked()
        shown = self._read_ris_demographics() if inject else {}
        other = self._other_order(shown)
        if other:
            ris_msg, ris_tone = other, "warning"
        elif inject and screen is not None and not self._write_despite_screen(screen):
            ris_msg, ris_tone = "左機畫面是其他病人，已取消注入 RIS", "warning"
        elif inject and not self._claim_ris(self._prior_loader, self._current_prior_case, shown):
            ris_msg = "已取消注入 RIS"
            ris_tone = "warning"
        elif inject:
            staged = handoff_progress.staged_texts(self._claimed_case)
            # The very order that was claimed and no other, now and after a question.
            order = self._claimed_order
            exact = {"verified_order": order} if order else {}
            inj = self._inject_ris(report_txt, pinfo["patientId"], mode="mammo_replace",
                                   expected_accession=order["acc"] if order else pinfo["accessionNumber"] or None,
                                   **({"staged": staged} if staged else {}), **exact)
            if not inj.ok and inj.error in mammo_ris_inject.CHOICE_ERRORS:
                d = inj.to_dict()
                next_mode = self._prompt_anchor_not_found(d)
                if next_mode:
                    inj = self._inject_ris(
                        report_txt,
                        pinfo["patientId"],
                        mode=next_mode,
                        expected_accession=d.get("risAccession") or None,
                        expected_existing_hash=d.get("existingHash") or None,
                        **exact,
                    )
                else:
                    ris_msg = "已取消注入 RIS"
                    ris_tone = "warning"

            if not ris_msg:
                injected, unconfirmed = inj.ok, inj.unconfirmed
                if inj.ok:
                    ris_msg = "已注入 RIS Exam 欄"
                    self._refresh_ris_badge_match()
                elif unconfirmed:
                    ris_msg = f"已執行寫入，結果待核對（{inj.message or inj.error}）"
                    ris_tone = "danger"
                else:
                    ris_msg = f"RIS 未注入（{inj.message or inj.error}）"
                    ris_tone = "warning"
        elif not self._update_ris_gate_ui():
            ris_msg = f"非 {', '.join(RIS_ALLOWED_RADIOLOGISTS)} 醫師，略過 RIS 注入"
        else:
            ris_msg = "未勾選自動注入 RIS"

        uploaded = bool(upload_res and upload_res.get("ok"))
        # "Sent" is about RIS. The upload alone counts only when nothing was to be written there.
        sent = self._claimed_case if injected else self._current_prior_case if uploaded and not inject else None
        if sent:
            self._handoff_recorder.mark(*sent, "sent")

        if not send_odt:
            reason = ("無可疑病灶" if not findings else
                      "醫囑名稱不符" if self._order_name else "未取得本次醫囑名稱")
            self._set_status(f"已複製報告｜{reason}，未送 ODT｜{ris_msg}", ris_tone)
            return ris_tone == "success"

        if upload_res and upload_res.get("ok"):
            self._set_status(f"已複製並上傳 ODT 至 mammo_docx/ ｜ {ris_msg}。", ris_tone)
            return not unconfirmed

        err_detail = str((upload_res or {}).get("error") or "無法連線 report_api.php")
        self._set_status(f"報告已複製｜伺服器上傳失敗：{err_detail}｜{ris_msg}", "danger")
        return False

    def _refresh_stats_pill(self) -> None:
        today_cnt, sess_cnt = self._stats.get_today_and_session_counts()
        self._stats_btn.setText(f"今日已儲存：{today_cnt} 人（本次：{sess_cnt} 人）")

    def open_stats_dialog(self) -> None:
        dlg = StatsDialog(self._stats, theme_name=self._theme, scale_mult=self._scale_mult, parent=self)
        dlg.exec()
        self._refresh_stats_pill()

    def open_settings_dialog(self) -> None:
        dlg = SettingsDialog(self._get_config(), theme_name=self._theme, scale_mult=self._scale_mult, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_cfg = dlg.result_config()
            self._persist_config(new_cfg)
            self._set_status("設定已儲存。", "success")
