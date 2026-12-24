"""Rad Soon PySide6 floating popup UI for mammography lesion entry."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from workstation import __version__
from workstation.clipboard_win import set_clipboard_text
from workstation.com_answers import Entry
from workstation.config import save_config
from workstation.serial_link import SerialSender, SerialSendResult
from workstation.ris_check import RisCheck, RisView
from workstation.ocr_engine import (
    CaptureResult,
    MeasurementCandidate,
    ScreenGrab,
    analyze_grab,
    grab_monitor_at,
    ocr_region_snip,
)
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
    SIDE_OPTIONS_4,
    decode_payload_meta,
    encode_payload,
    normalize_finding,
    payload_content,
    summarize_finding,
    validate_finding,
)
from workstation.ui_snip import SnipOverlay
from workstation.ui_theme import (
    build_qss,
    compute_qt_clamped_geometry,
    compute_scale_multiplier,
    get_theme,
    make_lucide_icon,
)
from workstation.ui_widgets import (
    FlowLayout,
    RsBadge,
    RsBanner,
    RsChoiceGroup,
    RsSegmentedControl,
    RsTextField,
    StatusDot,
    repolish,
)

_POPUP_TAB_LABELS = [
    ("mass", "1. Mass"),
    ("calc", "2. Calc"),
    ("asym", "3. Asym"),
    ("arch", "4. Arch"),
]

_SIDE_LABELS = {"Rt": "Rt. 右乳", "Lt": "Lt. 左乳"}

# Time for the window manager to remove a visible popup before the screen is grabbed again
_REGRAB_DELAY_MS = 150
# Usually the right PC has answered by then. Otherwise the window goes on and hears of it later
_QUICK_ANSWER_S = 0.25
# The right PC may have added such findings already, or still do so
_MAY_BE_ADDED = frozenset({"mismatch", "pending", "unconfirmed"})


def _pid_core(pid: str) -> str:
    """Chart numbers that differ only in leading zeros or hyphens may be one patient's. That is a
    reason to ask, never to treat them as equal."""
    core = pid.replace("-", "").upper()
    return core.lstrip("0") if core.isdigit() else core


@dataclass(eq=False)
class _Batch:
    """Findings that have been sent, until it is certain that the right PC has added them. Unchanged they
    are sent again under the same id, which the right PC adds only once."""

    payload: str
    findings: list[dict[str, Any]]
    current: bool  # the last one is still in the fields, not staged
    capture: int  # the capture that was on the screen
    port_setting: str = "auto"
    fallback: bool = False  # to the clipboard
    state: str = "new"  # "new": the right PC does not have it; "refused": nor will it; or _MAY_BE_ADDED
    on_clipboard: bool = False
    instead_of: _Batch | None = None  # other findings of which the outcome is open

    @property
    def payload_id(self) -> str:
        return str((decode_payload_meta(self.payload) or {}).get("id") or "")


class PopupWindow(QWidget):
    """Floating Rad Soon radiology lesion selector popup triggered near the cursor."""

    _ocr_done = Signal(int, object)
    _snip_done = Signal(int, object)
    # From other threads: the number of the attempt (and the result), the payload id and its state
    _arrived = Signal(int)
    _answered = Signal(int, object)
    _followed = Signal(str, object)

    def __init__(
        self,
        config_getter: Callable[[], dict[str, Any]],
        on_open_settings: Callable[[], None],
        on_config_changed: Callable[[dict[str, Any]], None] | None = None,
        serial_sender: SerialSender | None = None,
        notify: Callable[[str, bool], None] = lambda _text, _warning: None,
    ) -> None:
        """`notify(text, is_warning)` tells what became of findings while the window is closed. Without
        patient data."""
        super().__init__(None)
        self._get_config = config_getter
        self._on_open_settings = on_open_settings
        self._on_config_changed = on_config_changed
        self._serial_sender = serial_sender or SerialSender()
        self._notify = notify

        self._active_type: str = "mass"
        self._detected_side: str | None = None
        self._side_source: str = "待機中"
        # What OCR or the screen zone said, kept while the user picks another side
        self._ocr_side: tuple[str | None, str] = (None, "待機中")
        self._side_chosen = False  # by the user, for this picture: recognition that ends later must not undo it
        self._measurements: list[MeasurementCandidate] = []
        self._pid_user_edited: bool = False
        # Size / distance values the user chose; automatic pairing never overwrites these
        self._manual: dict[str, bool] = {"size": False, "distance": False}
        self._ocr_pending = False
        self._pid_detected = False
        self._pid_error = False
        self._queue: list[dict[str, Any]] = []
        # Whose the staged findings are: (chart number, study date) at the time they were staged, and
        # the capture they were staged in. The fields may show another patient any time later.
        self._queue_case: tuple[str, str] | None = None
        self._queue_seq = 0
        self._case_error = False
        self._batch: _Batch | None = None
        self._sending = False  # self._batch, right now
        self._attempt = 0
        self._stop_following: Callable[[], None] = lambda: None
        self._opening = False   # between the hotkey and the window being shown
        self._snipping = False  # hidden while a ruler is marked; it comes back by itself
        self._last_cursor_phys: tuple[int, int] = (200, 200)
        self._capture_seq: int = 0
        self._dragging = False
        self._drag_offset = QPoint()

        cfg = self._get_config()
        self._theme: str = str(cfg.get("theme", "dark"))
        self._scale_mult: float = 1.0
        self._applied_qss_key: tuple[str, float] | None = None

        self._groups: dict[str, RsChoiceGroup] = {}
        self._type_frames: dict[str, QWidget] = {}
        self._snip_overlay: SnipOverlay | None = None

        self.setWindowTitle(f"Mammo Soon v{__version__}")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )

        self._build_ui()
        self._ocr_done.connect(self._apply_capture_result)
        self._snip_done.connect(self._on_snip_done)
        self._arrived.connect(self._on_arrived)
        self._answered.connect(self._on_answered)
        self._followed.connect(self._on_followed)
        self._ris_check = RisCheck(
            lambda *a, **k: self._serial_sender.ask(*a, **k), self._right_pc_knows, self)
        self._ris_check.changed.connect(self._show_ris_view)

        self._apply_theme_and_scale(self._theme, 1.0)
        self.switch_tab("mass", relayout=False)
        self._render_chips(relayout=False)
        self._render_queue(relayout=False)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._shell = QFrame(self)
        self._shell.setObjectName("WindowShell")
        shell_lay = QVBoxLayout(self._shell)
        shell_lay.setContentsMargins(1, 1, 1, 1)
        shell_lay.setSpacing(0)
        outer.addWidget(self._shell)

        # --- WindowHeader (draggable) ---
        self._header = QFrame(self._shell)
        self._header.setObjectName("WindowHeader")
        hdr_lay = QVBoxLayout(self._header)
        hdr_lay.setContentsMargins(16, 11, 16, 10)
        hdr_lay.setSpacing(5)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)

        self._side_hero = QLabel("側別未確定", self._header)
        self._side_hero.setObjectName("SideHero")
        self._side_hero.setProperty("side_state", "unknown")
        self._side_hero.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row1.addWidget(self._side_hero)

        self._side_badge = RsBadge("待機中", tone="neutral", parent=self._header)
        row1.addWidget(self._side_badge)

        self._flip_btn = QPushButton("切換 L/R", self._header)
        self._flip_btn.setProperty("variant", "ghost")
        self._flip_btn.setProperty("size", "sm")
        self._flip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._flip_btn.clicked.connect(self._flip_side)
        row1.addWidget(self._flip_btn)

        row1.addStretch(1)

        self._snip_btn = QPushButton("框選尺標", self._header)
        self._snip_btn.setProperty("variant", "secondary")
        self._snip_btn.setProperty("size", "sm")
        self._snip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._snip_btn.clicked.connect(self._start_snip)
        row1.addWidget(self._snip_btn)

        self._theme_btn = QToolButton(self._header)
        self._theme_btn.setProperty("variant", "icon")
        self._theme_btn.setToolTip("切換深淺主題")
        self._theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_btn.clicked.connect(self._toggle_theme)
        row1.addWidget(self._theme_btn)

        self._settings_btn = QToolButton(self._header)
        self._settings_btn.setProperty("variant", "icon")
        self._settings_btn.setToolTip("設定與 5MP OCR 測試")
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.clicked.connect(self._open_settings)
        row1.addWidget(self._settings_btn)

        self._close_btn = QToolButton(self._header)
        self._close_btn.setProperty("variant", "icon")
        self._close_btn.setToolTip("關閉 (Esc)")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self.hide)
        row1.addWidget(self._close_btn)

        hdr_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)
        self._source_lbl = QLabel("準備就緒", self._header)
        self._source_lbl.setObjectName("HeaderMeta")
        row2.addWidget(self._source_lbl)

        self._pid_badge = RsBadge("PID 未偵測", tone="warning", mono=True, parent=self._header)
        self._pid_badge.setProperty("large", "true")
        row2.addWidget(self._pid_badge)
        self._other_pid_btn = QPushButton("其他 PID 候選", self._header)
        self._other_pid_btn.setProperty("variant", "link")
        self._other_pid_menu = QMenu(self._other_pid_btn)
        self._other_pid_menu.triggered.connect(lambda action: self._select_pid(action.text()))
        self._other_pid_btn.setMenu(self._other_pid_menu)
        self._other_pid_btn.hide()
        row2.addWidget(self._other_pid_btn)
        row2.addStretch(1)
        hdr_lay.addLayout(row2)

        shell_lay.addWidget(self._header)

        # --- Scrollable Body ---
        self._scroll = QScrollArea(self._shell)
        self._scroll.setObjectName("BodyScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self._body_content = QWidget(self._scroll)
        self._body_content.setObjectName("BodyContent")
        body_lay = QVBoxLayout(self._body_content)
        body_lay.setContentsMargins(16, 12, 16, 12)
        body_lay.setSpacing(12)

        # What the right PC says about this patient. To read only; nothing here goes into a field
        self._ris_banner = RsBanner("danger", theme_name=self._theme, parent=self._body_content)
        body_lay.addWidget(self._ris_banner)
        self._draft_lbl = QLabel("", self._body_content)
        self._draft_lbl.setObjectName("EmptyHint")
        self._draft_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._draft_lbl.setWordWrap(True)
        self._draft_lbl.hide()
        body_lay.addWidget(self._draft_lbl)
        self._draft_banner = RsBanner("warning", theme_name=self._theme, parent=self._body_content)
        body_lay.addWidget(self._draft_banner)

        # 4 Finding Tabs
        self._tab_seg = RsSegmentedControl(_POPUP_TAB_LABELS, parent=self._body_content)
        self._tab_seg.changed.connect(lambda ft: self.switch_tab(ft, relayout=True))
        body_lay.addWidget(self._tab_seg)

        # Ruler Measurements Section
        meas_sec = QVBoxLayout()
        meas_sec.setSpacing(6)
        meas_hdr = QHBoxLayout()
        meas_hdr.setContentsMargins(0, 0, 0, 0)
        meas_hdr.setSpacing(8)
        meas_title = QLabel("偵測尺標 (cm)", self._body_content)
        meas_title.setObjectName("SectionTitle")
        meas_hdr.addWidget(meas_title)
        meas_hdr.addStretch(1)

        self._chip_target_seg = RsSegmentedControl(
            [("auto", "自動"), ("size", "Size"), ("distance", "Distance")],
            compact=True,
            parent=self._body_content,
        )
        meas_hdr.addWidget(self._chip_target_seg)
        meas_sec.addLayout(meas_hdr)

        self._chips_host = QWidget(self._body_content)
        self._chips_flow = FlowLayout(self._chips_host, margin=0, h_spacing=6, v_spacing=6)
        meas_sec.addWidget(self._chips_host)

        self._chips_empty = QFrame(self._body_content)
        self._chips_empty.setObjectName("EmptyState")
        ce_lay = QHBoxLayout(self._chips_empty)
        ce_lay.setContentsMargins(12, 8, 12, 8)
        ce_lbl = QLabel("未偵測到尺標，可直接輸入數值或按上方「框選尺標」", self._chips_empty)
        ce_lbl.setObjectName("EmptyHint")
        ce_lbl.setWordWrap(True)
        ce_lay.addWidget(ce_lbl)
        meas_sec.addWidget(self._chips_empty)

        # Responsive Numeric Fields (FlowLayout wraps smoothly on narrow/scaled screens)
        self._fields_host = QWidget(self._body_content)
        self._fields_flow = FlowLayout(self._fields_host, margin=0, h_spacing=8, v_spacing=8)

        self._dist_field = RsTextField(
            "Distance from nipple", placeholder="0.0", unit="cm", parent=self._fields_host
        )
        self._size_field = RsTextField(
            "Size",
            placeholder="0.0",
            unit="cm",
            action_text="互換",
            on_action=self._swap_size_distance,
            parent=self._fields_host,
        )
        self._dist_field.edit.textEdited.connect(lambda _t: self._mark_manual("distance"))
        self._size_field.edit.textEdited.connect(lambda _t: self._mark_manual("size"))
        self._date_field = RsTextField(
            "Study Date", placeholder="YYYY-MM-DD", parent=self._fields_host
        )

        self._pid_field = RsTextField(
            "病歷號 (PID)", placeholder="例: 0291880", parent=self._fields_host
        )
        self._pid_field.edit.textEdited.connect(self._on_pid_edited)
        self._date_field.edit.textEdited.connect(lambda _t: self._compare_with_ris(typing=True))

        self._fields_flow.addWidget(self._dist_field)
        self._fields_flow.addWidget(self._size_field)
        self._fields_flow.addWidget(self._date_field)
        self._fields_flow.addWidget(self._pid_field)
        meas_sec.addWidget(self._fields_host)
        body_lay.addLayout(meas_sec)

        div = QFrame(self._body_content)
        div.setObjectName("Divider")
        body_lay.addWidget(div)

        # Common Choice Groups
        self._groups["side"] = RsChoiceGroup(
            "Side",
            [(value, _SIDE_LABELS.get(value, label)) for value, label in SIDE_OPTIONS_4],
            mode="single",
            theme_name=self._theme,
            prominent_values={"Rt", "Lt"},
            parent=self._body_content,
        )
        for side in _SIDE_LABELS:
            self._groups["side"].buttons()[side].setProperty("side", side.lower())
        self._groups["side"].changed.connect(self._on_side_changed)
        body_lay.addWidget(self._groups["side"])

        self._groups["quadrant"] = RsChoiceGroup(
            "Quadrant",
            QUADRANT_OPTIONS,
            mode="multi",
            hint="可複選",
            theme_name=self._theme,
            parent=self._body_content,
        )
        self._groups["quadrant"].changed.connect(self._on_quadrant_changed)
        body_lay.addWidget(self._groups["quadrant"])

        self._groups["hemisphere"] = RsChoiceGroup(
            "One view only",
            HEMISPHERE_OPTIONS,
            mode="single",
            hint="單面檢出；與 Quadrant 互斥",
            theme_name=self._theme,
            parent=self._body_content,
        )
        self._groups["hemisphere"].changed.connect(self._on_hemisphere_changed)
        body_lay.addWidget(self._groups["hemisphere"])

        self._groups["depth"] = RsChoiceGroup(
            "Depth", DEPTH_OPTIONS, mode="single", theme_name=self._theme, parent=self._body_content
        )
        body_lay.addWidget(self._groups["depth"])

        # Type-specific sections
        mass_w = QWidget(self._body_content)
        mass_l = QVBoxLayout(mass_w)
        mass_l.setContentsMargins(0, 0, 0, 0)
        mass_l.setSpacing(12)
        self._groups["shape"] = RsChoiceGroup(
            "Shape", MASS_SHAPE_OPTIONS, mode="single", theme_name=self._theme, parent=mass_w
        )
        self._groups["margin"] = RsChoiceGroup(
            "Margin", MASS_MARGIN_OPTIONS, mode="single", theme_name=self._theme, parent=mass_w
        )
        self._groups["density"] = RsChoiceGroup(
            "Density", MASS_DENSITY_OPTIONS, mode="single", theme_name=self._theme, parent=mass_w
        )
        mass_l.addWidget(self._groups["shape"])
        mass_l.addWidget(self._groups["margin"])
        mass_l.addWidget(self._groups["density"])
        self._type_frames["mass"] = mass_w
        body_lay.addWidget(mass_w)

        calc_w = QWidget(self._body_content)
        calc_l = QVBoxLayout(calc_w)
        calc_l.setContentsMargins(0, 0, 0, 0)
        calc_l.setSpacing(12)
        self._groups["distribution"] = RsChoiceGroup(
            "Distribution", CALC_DISTRIBUTION_OPTIONS, mode="single", theme_name=self._theme, parent=calc_w
        )
        self._groups["morphology"] = RsChoiceGroup(
            "Morphology", CALC_MORPHOLOGY_OPTIONS, mode="single", theme_name=self._theme, parent=calc_w
        )
        calc_l.addWidget(self._groups["distribution"])
        calc_l.addWidget(self._groups["morphology"])
        self._type_frames["calc"] = calc_w
        body_lay.addWidget(calc_w)

        asym_w = QWidget(self._body_content)
        asym_l = QVBoxLayout(asym_w)
        asym_l.setContentsMargins(0, 0, 0, 0)
        asym_l.setSpacing(12)
        self._groups["asymType"] = RsChoiceGroup(
            "Type", ASYM_TYPE_OPTIONS, mode="single", theme_name=self._theme, parent=asym_w
        )
        asym_l.addWidget(self._groups["asymType"])
        self._type_frames["asym"] = asym_w
        body_lay.addWidget(asym_w)

        arch_w = QWidget(self._body_content)
        self._type_frames["arch"] = arch_w
        body_lay.addWidget(arch_w)

        # Validation Banner
        self._error_banner = RsBanner("danger", theme_name=self._theme, parent=self._body_content)
        body_lay.addWidget(self._error_banner)

        # Queue Section
        q_sec = QVBoxLayout()
        q_sec.setSpacing(6)
        q_hdr = QHBoxLayout()
        q_hdr.setContentsMargins(0, 0, 0, 0)
        self._queue_title = QLabel("暫存病灶 (0)", self._body_content)
        self._queue_title.setObjectName("SectionTitle")
        q_hdr.addWidget(self._queue_title)
        q_hdr.addStretch(1)
        self._clear_q_btn = QPushButton("清空", self._body_content)
        self._clear_q_btn.setProperty("variant", "link")
        self._clear_q_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_q_btn.clicked.connect(self._clear_queue)
        self._clear_q_btn.hide()
        q_hdr.addWidget(self._clear_q_btn)
        q_sec.addLayout(q_hdr)

        self._queue_empty_lbl = QLabel("無暫存病灶，可直接填寫後傳送", self._body_content)
        self._queue_empty_lbl.setObjectName("EmptyHint")
        q_sec.addWidget(self._queue_empty_lbl)

        self._queue_list = QFrame(self._body_content)
        self._queue_list.setObjectName("LogList")
        self._queue_list_lay = QVBoxLayout(self._queue_list)
        self._queue_list_lay.setContentsMargins(0, 0, 0, 0)
        self._queue_list_lay.setSpacing(0)
        self._queue_list.hide()
        q_sec.addWidget(self._queue_list)

        body_lay.addLayout(q_sec)
        body_lay.addStretch(1)

        self._scroll.setWidget(self._body_content)
        shell_lay.addWidget(self._scroll, 1)

        # --- ActionBar (pinned bottom) ---
        self._footer = QFrame(self._shell)
        self._footer.setObjectName("ActionBar")
        foot_lay = QHBoxLayout(self._footer)
        foot_lay.setContentsMargins(16, 9, 16, 9)
        foot_lay.setSpacing(8)

        self._status_dot = StatusDot(self._footer, tone="accent", theme_name=self._theme)
        foot_lay.addWidget(self._status_dot)

        self._status_lbl = QLabel("準備就緒", self._footer)
        self._status_lbl.setObjectName("StatusText")
        self._status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        foot_lay.addWidget(self._status_lbl, 1)

        self._reset_btn = QPushButton("清除", self._footer)
        self._reset_btn.setProperty("variant", "ghost")
        self._reset_btn.setProperty("size", "sm")
        self._reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_btn.clicked.connect(self._reset_clicked)
        foot_lay.addWidget(self._reset_btn)

        self._add_q_btn = QPushButton("加入暫存", self._footer)
        self._add_q_btn.setProperty("variant", "secondary")
        self._add_q_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_q_btn.clicked.connect(self._add_to_queue)
        foot_lay.addWidget(self._add_q_btn)

        self._send_btn = QPushButton("傳送到報告頁", self._footer)
        self._send_btn.setProperty("variant", "primary")
        self._send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_btn.clicked.connect(self._send_to_clipboard)
        foot_lay.addWidget(self._send_btn)

        self._send_kbd = QLabel("Ctrl Enter", self._footer)
        self._send_kbd.setProperty("role", "kbd")
        foot_lay.addWidget(self._send_kbd)

        shell_lay.addWidget(self._footer)

        # Shortcuts
        QShortcut(QKeySequence("Escape"), self, activated=self.hide)
        QShortcut(QKeySequence("Alt+1"), self, activated=lambda: self.switch_tab("mass"))
        QShortcut(QKeySequence("Alt+2"), self, activated=lambda: self.switch_tab("calc"))
        QShortcut(QKeySequence("Alt+3"), self, activated=lambda: self.switch_tab("asym"))
        QShortcut(QKeySequence("Alt+4"), self, activated=lambda: self.switch_tab("arch"))
        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._send_to_clipboard)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._send_to_clipboard)

    # --- Drag support on WindowHeader ---
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos_in_hdr = self._header.mapFrom(self, event.position().toPoint())
            if self._header.rect().contains(pos_in_hdr):
                child = self._header.childAt(pos_in_hdr)
                if not isinstance(child, (QPushButton, QToolButton)):
                    self._dragging = True
                    self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False
        super().mouseReleaseEvent(event)

    # --- Theme & DPI Scaling ---
    def _apply_theme_and_scale(self, theme_name: str, scale_mult: float) -> None:
        self._theme = "light" if str(theme_name).lower() == "light" else "dark"
        self._scale_mult = scale_mult
        key = (self._theme, round(scale_mult, 3))
        if self._applied_qss_key != key:
            self.setStyleSheet(build_qss(self._theme, scale_mult))
            self._applied_qss_key = key

        t = get_theme(self._theme)
        icon_sz = max(12, round(14 * scale_mult))
        self._flip_btn.setIcon(make_lucide_icon("flip", t["text_secondary"], icon_sz))
        self._flip_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._snip_btn.setIcon(make_lucide_icon("crop", t["text_primary"], icon_sz))
        self._snip_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._theme_btn.setIcon(
            make_lucide_icon("sun" if self._theme == "dark" else "moon", t["text_secondary"], icon_sz)
        )
        self._theme_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._settings_btn.setIcon(make_lucide_icon("settings", t["text_secondary"], icon_sz))
        self._settings_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._close_btn.setIcon(make_lucide_icon("close", t["text_secondary"], icon_sz))
        self._close_btn.setIconSize(QSize(icon_sz, icon_sz))
        self._add_q_btn.setIcon(make_lucide_icon("plus", t["text_primary"], icon_sz))
        self._add_q_btn.setIconSize(QSize(icon_sz, icon_sz))

        for grp in self._groups.values():
            grp.refresh_theme(self._theme)
        for banner in (self._error_banner, self._ris_banner, self._draft_banner):
            banner.refresh_theme(self._theme)
        # Room for the side stripe on either edge of the header
        edge = max(16, round(8 * scale_mult) + 10)
        self._header.layout().setContentsMargins(edge, 11, edge, 10)
        self._status_dot.set_status("accent", self._theme)

    def apply_config(self, new_cfg: dict[str, Any]) -> None:
        scr = self.screen() or QGuiApplication.primaryScreen()
        dpr = float(scr.devicePixelRatio() or 1.0) if scr else 1.0
        mult = compute_scale_multiplier(new_cfg.get("ui_scale", "auto"), dpr)
        self._apply_theme_and_scale(new_cfg.get("theme", "dark"), mult)
        if self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _toggle_theme(self) -> None:
        next_theme = "light" if self._theme == "dark" else "dark"
        cfg = dict(self._get_config())
        cfg["theme"] = next_theme
        save_config(cfg)
        if self._on_config_changed is not None:
            self._on_config_changed(cfg)
        else:
            self.apply_config(cfg)

    # --- Public Entrypoints ---
    @property
    def in_use(self) -> bool:
        """A finding is being entered, also while the window is hidden for a screen grab."""
        return self.isVisible() or self._opening or self._snipping

    @property
    def has_staged_findings(self) -> bool:
        """Findings of a patient that have not been sent, whether or not the window is open."""
        return bool(self._queue)

    @property
    def entry(self) -> Entry:
        """For the right PC, see answer_status(). On the GUI thread."""
        return Entry(len(self._queue), self.in_use, self._queue_case[0] if self._queue_case is not None else "")

    def trigger_at_cursor(self, mx: int, my: int) -> None:
        """Grab the PACS screen under physical (mx, my), then open the popup and run OCR.

        The screen is grabbed before the popup is drawn: otherwise OCR reads the popup's own
        text (such as the PID placeholder) and misses the PACS text the popup covers.
        """
        self._last_cursor_phys = (mx, my)
        self._opening = True
        self._capture_seq += 1
        overlay, self._snip_overlay = self._snip_overlay, None
        if overlay is not None:
            overlay.close()  # a new capture replaces the marking, and must not show the overlay
        seq = self._capture_seq
        if self.isVisible() or overlay is not None:
            self.hide()
            QTimer.singleShot(_REGRAB_DELAY_MS, lambda: self._grab_and_open(seq, mx, my))
        else:
            self._grab_and_open(seq, mx, my)

    def _grab_and_open(self, seq: int, mx: int, my: int) -> None:
        if seq != self._capture_seq:
            return
        grab: ScreenGrab | Exception
        try:
            grab = grab_monitor_at(mx, my)
        except Exception as exc:
            grab = exc

        cfg = self._get_config()
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        dpr = float(scr.devicePixelRatio() or 1.0) if scr else 1.0
        mult = compute_scale_multiplier(cfg.get("ui_scale", "auto"), dpr)
        self._apply_theme_and_scale(cfg.get("theme", "dark"), mult)

        self._ris_check.clear()
        self._complete_staged_case()  # the fields still show the capture that ends now
        self._reset_current_fields(keep_side=False, relayout=False)
        self._measurements = []
        self._other_pid_menu.clear()
        self._other_pid_btn.hide()
        self._pid_user_edited = False
        self._ocr_pending = True
        self._pid_detected = False
        self._date_field.setText("")
        self._pid_field.setText("")
        self._update_pid_badge("")
        self._side_chosen = False
        self._ocr_side = (None, "正在辨識左右側與尺標...")
        self._refresh_side_banner()
        self._set_footer_status("OCR 辨識中...", "accent")
        self._render_chips(relayout=False)
        self._set_error("", relayout=False)
        self._render_queue(relayout=False)

        self._fit_and_position(preserve_pos=False)
        self.show()
        self._opening = self._snipping = False
        self.raise_()
        self.activateWindow()

        threading.Thread(
            target=self._ocr_worker, args=(seq, grab, dict(cfg)), daemon=True
        ).start()

    def _ocr_worker(self, seq: int, grab: ScreenGrab | Exception, cfg: dict[str, Any]) -> None:
        if isinstance(grab, Exception):
            res = CaptureResult(side=None, side_source="擷取失敗", error=str(grab))
        else:
            res = analyze_grab(grab, cfg, include_preview=False)
        self._ocr_done.emit(seq, res)

    def _apply_capture_result(self, seq: int, res: CaptureResult) -> None:
        if seq != self._capture_seq:
            return
        self._ocr_pending = False
        self._pid_detected = bool(res.pid_candidates)
        if self._pid_error:
            self._set_error("", relayout=False)
        self._ocr_side = (res.side, res.side_source)
        if res.side and not res.error and not self._side_chosen:
            self._groups["side"].set(res.side)
        self._refresh_side_banner()
        if res.error:
            self._set_footer_status("OCR 警示", "warning")
        else:
            self._set_footer_status("已讀取 PACS 畫面", "success")

        self._measurements = list(res.measurements)
        if res.study_date:
            self._date_field.setText(res.study_date)
        # The PACS shows one patient at a time: any chart number on screen will do.
        self._other_pid_menu.clear()
        for pid in res.pid_candidates[1:]:
            self._other_pid_menu.addAction(pid)
        self._other_pid_btn.setVisible(not self._other_pid_menu.isEmpty())
        if not self._pid_user_edited:
            pid = res.pid_candidates[0] if res.pid_candidates else ""
            self._pid_field.setText(pid)
            self._update_pid_badge(pid)
        self._render_chips(relayout=False)
        self._auto_fill_measurements()
        self._complete_staged_case()
        self._show_case_conflict()
        self._compare_with_ris()
        if self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _fit_and_position(
        self,
        *,
        preserve_pos: bool = False,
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

        cfg = self._get_config()
        mult = compute_scale_multiplier(cfg.get("ui_scale", "auto"), dpr)
        if self._applied_qss_key != (self._theme, round(mult, 3)):
            self._apply_theme_and_scale(self._theme, mult)

        desired_w = round(560 * mult)
        target_w = min(desired_w, max(280, avail.width() - 24))
        body_inner_w = max(220, target_w - 18)

        self._body_content.setFixedWidth(body_inner_w)
        # Two values per row, so that each has room for large digits; one on a very narrow screen
        margins = self._body_content.layout().contentsMargins()
        row_w = body_inner_w - margins.left() - margins.right()
        half = (row_w - 8) // 2
        for field in (self._dist_field, self._size_field, self._date_field, self._pid_field):
            field.setFixedWidth(half if half >= round(170 * mult) else row_w)
        if self._body_content.layout() is not None:
            self._body_content.layout().activate()
        self.layout().activate()

        content_h = self._body_content.layout().totalHeightForWidth(body_inner_w)
        if content_h <= 0:
            content_h = self._body_content.sizeHint().height()

        hdr_h = self._header.sizeHint().height()
        foot_h = self._footer.sizeHint().height()
        desired_h = hdr_h + content_h + foot_h + 6

        cur_pt = QCursor.pos()
        x, y, w, h = compute_qt_clamped_geometry(
            cur_pt.x(),
            cur_pt.y(),
            avail.x(),
            avail.y(),
            avail.width(),
            avail.height(),
            target_w,
            desired_h,
            anchor_mode="preserve" if preserve_pos else "cursor",
            margin=12,
            min_w=min(target_w, 340),
            min_h=200,
            cur_x=self.x(),
            cur_y=self.y(),
        )
        self.setGeometry(x, y, w, h)

    # --- Tabs & Options ---
    def switch_tab(self, ftype: str, *, relayout: bool = True) -> None:
        if ftype not in FINDING_TYPES:
            return
        self._active_type = ftype
        self._tab_seg.set_current(ftype, emit=False)

        for t, frame in self._type_frames.items():
            frame.setVisible(t == ftype)

        is_mass = ftype == "mass"
        self._size_field.setVisible(is_mass)
        self._chip_target_seg.setVisible(is_mass)
        self._fields_flow.invalidate()

        side_grp = self._groups["side"]
        side = side_grp.get()
        allow_multi = ftype not in ("asym", "arch")
        side_grp.set_option_visible("Multiple, Unilateral", allow_multi)
        side_grp.set_option_visible("Multiple, Bilateral", allow_multi)
        if side_grp.get() != side:
            self._side_chosen = False
            self._refresh_side_banner()

        self._auto_fill_measurements()
        if relayout and self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _on_quadrant_changed(self) -> None:
        if self._groups["quadrant"].get():
            self._groups["hemisphere"].clear()

    def _on_hemisphere_changed(self) -> None:
        if self._groups["hemisphere"].get():
            self._groups["quadrant"].clear()

    def _set_side_banner(self, side: str | None, source: str) -> None:
        self._detected_side = side
        self._side_source = source
        if side in _SIDE_LABELS:
            ocr = self._ocr_side[0]
            manual = source.startswith("手動")
            if manual and ocr in _SIDE_LABELS and ocr != side:
                source += f"，與判讀的 {_SIDE_LABELS[ocr]} 不同"
                self._side_badge.set_tone("warning")
            else:
                self._side_badge.set_tone("accent")
            self._side_badge.setText("手動" if manual else "自動")
            self._show_side(side.lower(), _SIDE_LABELS[side])
        else:
            self._side_badge.setText("待機中")
            self._side_badge.set_tone("warning")
            self._show_side("unknown", "側別未確定")
        self._source_lbl.setText(source)

    def _show_side(self, state: str, text: str) -> None:
        self._side_hero.setText(text)
        for widget in (self._side_hero, self._header):
            widget.setProperty("side_state", state)
            repolish(widget)

    def _on_side_changed(self) -> None:
        """A side chip was clicked."""
        self._side_chosen = self._groups["side"].get() is not None
        self._refresh_side_banner()

    def _refresh_side_banner(self, how: str = "手動選擇") -> None:
        """The banner must never contradict the side that will be sent, so it follows the chips."""
        self._warn_of_removed_side()
        side, (ocr, source) = self._groups["side"].get(), self._ocr_side
        if side in _SIDE_LABELS:
            self._set_side_banner(side, source if side == ocr else how)
        elif side is not None:
            self._side_badge.setText("手動")
            self._side_badge.set_tone("accent")
            self._source_lbl.setText(how)
            if side == "Multiple, Bilateral":
                self._show_side("both", "雙側 Rt. + Lt.")
            else:
                self._show_side("unknown", "單側多發（未指明左右）")
        else:
            self._set_side_banner(None, f"請選擇側別（判讀為 {_SIDE_LABELS[ocr]}）" if ocr in _SIDE_LABELS else source)
            self._detected_side = ocr

    def _flip_side(self) -> None:
        cur = self._groups["side"].get() or self._detected_side
        self._groups["side"].set("Lt" if cur == "Rt" else "Rt")
        self._side_chosen = True
        self._refresh_side_banner("手動切換")

    def _swap_size_distance(self) -> None:
        s = self._size_field.text()
        d = self._dist_field.text()
        self._size_field.setText(d)
        self._dist_field.setText(s)
        # Swapping is the user's choice for both fields
        self._manual = {"size": True, "distance": True}

    def _field(self, target: str) -> Any:
        return self._size_field if target == "size" else self._dist_field

    def _mark_manual(self, target: str) -> None:
        self._manual[target] = True

    def _clear_layout_widgets(self, lay) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _render_chips(self, *, relayout: bool = True) -> None:
        self._clear_layout_widgets(self._chips_flow)
        if not self._measurements:
            self._chips_host.hide()
            self._chips_empty.show()
        else:
            self._chips_empty.hide()
            self._chips_host.show()
            for m in self._measurements[:6]:
                scope_txt = "本圖" if m.scope == "viewport" else ("同側" if m.scope == "same_side" else "")
                parts = [f"{m.value_cm} cm"]
                if m.raw_text:
                    parts.append(m.raw_text)
                if scope_txt:
                    parts.append(scope_txt)
                btn = QPushButton(" · ".join(parts), self._chips_host)
                btn.setProperty("role", "chip")
                btn.setProperty("mono", "true")
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _chk=False, val=m.value_cm: self._apply_chip(val))
                self._chips_flow.addWidget(btn)
        if relayout and self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _current_view_measurements(self) -> list[MeasurementCandidate]:
        """Readings judged to be on the image under the cursor (本圖); the rest are candidates."""
        return [m for m in self._measurements if m.scope == "viewport"]

    def _auto_fill_measurements(self) -> None:
        own = self._current_view_measurements()
        if not own:
            return
        if self._active_type == "mass":
            if len(own) >= 2 and self._can_auto_fill("size") and self._can_auto_fill("distance"):
                vals = sorted(own[:2], key=lambda c: float(c.value_cm))
                self._size_field.setText(vals[0].value_cm)
                self._dist_field.setText(vals[1].value_cm)
            elif self._can_auto_fill("size"):
                self._size_field.setText(own[0].value_cm)
        elif self._can_auto_fill("distance"):
            self._dist_field.setText(own[0].value_cm)

    def _can_auto_fill(self, target: str) -> bool:
        """Only an empty field the user has not set (by typing, a chip or 互換) is filled."""
        return not self._manual[target] and not self._field(target).text()

    def _paired_value(self, val_cm: str) -> str | None:
        """The other reading when the current image (本圖) has exactly two.

        Readings from other images are never filled in automatically; they stay as chips.
        """
        values = [m.value_cm for m in self._current_view_measurements()]
        if len(values) != 2 or val_cm not in values or len(set(values)) != 2:
            return None
        return next(v for v in values if v != val_cm)

    def _apply_chip(self, val_cm: str) -> None:
        if self._active_type != "mass":
            self._dist_field.setText(val_cm)
            self._mark_manual("distance")
            return
        target = self._chip_target_seg.current() or "auto"
        if target not in ("size", "distance"):
            # First pick is the size, the next one the distance
            target = "distance" if self._manual["size"] else "size"
        self._field(target).setText(val_cm)
        self._mark_manual(target)
        other = "distance" if target == "size" else "size"
        pair = self._paired_value(val_cm)
        if pair is not None and not self._manual[other]:
            self._field(other).setText(pair)

    # --- Manual Snip ---
    def _start_snip(self) -> None:
        self._snipping = True
        self.hide()
        mx, my = self._last_cursor_phys
        seq = self._capture_seq
        try:
            self._snip_overlay = SnipOverlay(self, mx, my, lambda rect: self._on_snip_finished(seq, rect))
        except Exception as exc:
            self._snip_done.emit(seq, exc)

    def _on_snip_finished(self, seq: int, rect: tuple[int, int, int, int] | None) -> None:
        if seq != self._capture_seq:
            return
        self._snip_overlay = None
        if rect is None:
            self._snip_done.emit(seq, None)
            return
        left, top, width, height = rect

        def _worker() -> None:
            result: Any
            try:
                result = ocr_region_snip(left, top, width, height)
            except Exception as exc:
                result = exc
            self._snip_done.emit(seq, result)  # always: the window stays hidden and in use until then

        # Let the dimmed overlay leave the screen before the region is grabbed
        QTimer.singleShot(
            _REGRAB_DELAY_MS, lambda: threading.Thread(target=_worker, daemon=True).start()
        )

    def _on_snip_done(self, seq: int, payload: Any) -> None:
        if seq == self._capture_seq:  # else a newer capture has already brought the window back
            self._apply_snip_result(payload)

    def _apply_snip_result(self, payload: Any) -> None:
        self.show()
        self._snipping = False
        self.raise_()
        self.activateWindow()
        if payload is None:
            self._fit_and_position(preserve_pos=True)
            return
        if isinstance(payload, Exception):
            self._set_error("框選辨識失敗，請重試或直接輸入數值。", relayout=False)
            self._set_footer_status(f"框選辨識失敗（{type(payload).__name__}）", "warning")
            self._fit_and_position(preserve_pos=True)
            return
        cands, raw_texts = payload
        if cands:
            existing_vals = {float(m.value_cm) for m in self._measurements}
            for c in cands:
                if all(abs(float(c.value_cm) - ev) >= 0.05 for ev in existing_vals):
                    self._measurements.insert(0, c)
                    existing_vals.add(float(c.value_cm))
            self._render_chips(relayout=False)
            self._apply_chip(cands[0].value_cm)
            self._set_error("", relayout=False)
            self._set_footer_status(f"框選辨識到 {cands[0].value_cm} cm", "success")
        else:
            preview = ", ".join(raw_texts[:3]) if raw_texts else "無文字"
            self._set_error(f"框選區域未偵測到 mm/cm 數值 (OCR: {preview})", relayout=False)
            self._set_footer_status("框選未偵測到數值", "warning")
        self._fit_and_position(preserve_pos=True)

    # --- Data, Queue & Clipboard ---
    def _collect_current_finding(self) -> dict[str, Any]:
        f: dict[str, Any] = {
            "type": self._active_type,
            "side": self._groups["side"].get(),
            "quadrant": self._groups["quadrant"].get(),
            "hemisphere": self._groups["hemisphere"].get(),
            "depth": self._groups["depth"].get(),
            "distance": self._dist_field.text(),
        }
        if self._active_type == "mass":
            f["size"] = self._size_field.text()
            f["shape"] = self._groups["shape"].get()
            f["margin"] = self._groups["margin"].get()
            f["density"] = self._groups["density"].get()
        elif self._active_type == "calc":
            f["distribution"] = self._groups["distribution"].get()
            f["morphology"] = self._groups["morphology"].get()
        elif self._active_type == "asym":
            f["asymType"] = self._groups["asymType"].get()
        return normalize_finding(f)

    def _has_any_current_input(self) -> bool:
        if self._dist_field.text() or self._size_field.text():
            return True
        for name, grp in self._groups.items():
            if name == "side":
                continue
            if grp.get():
                return True
        return False

    def _reset_current_fields(self, keep_side: bool = True, *, relayout: bool = True) -> None:
        side_val = self._groups["side"].get() if keep_side else None
        for grp in self._groups.values():
            grp.clear()
        if keep_side and side_val:
            self._groups["side"].set(side_val)
        self._refresh_side_banner()
        self._dist_field.setText("")
        self._size_field.setText("")
        self._manual = {"size": False, "distance": False}
        self._set_error("", relayout=False)
        if relayout and self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _reset_clicked(self) -> None:
        if not self._queue:
            self._forget_batch()
        self._reset_current_fields(keep_side=True)

    # --- Whose are the staged findings? ---
    def _bind_staged_case(self) -> None:
        """The staged findings belong to the patient in the fields, as shown in this capture."""
        self._queue_case = (self._pid_field.text().strip(), self._date_field.text().strip())
        self._queue_seq = self._capture_seq

    def _complete_staged_case(self) -> None:
        """Staged before this capture's chart number was read or typed in: it is theirs. The date
        may be corrected within the capture. A chart number they already have is never changed here."""
        if not self._queue or self._queue_case is None or self._queue_seq != self._capture_seq:
            return
        staged_pid, staged_date = self._queue_case
        pid, date = self._pid_field.text().strip(), self._date_field.text().strip()
        if pid and (not staged_pid or staged_pid.upper() == pid.upper()):
            self._queue_case = (pid, date or staged_date)

    def _case_conflict(self) -> str:
        """May the staged findings go with the patient in the fields?

        ""         yes
        "changed"  the chart number was changed since, in the same capture: a corrected reading or
                   a slip, so the user has to say that all of them move to the new number
        "other"    no, another capture shows another patient
        "unsure"   a chart number is missing or written differently, or the study dates differ
        """
        if not self._queue or self._queue_case is None:
            return ""
        staged_pid, staged_date = self._queue_case
        pid, date = self._pid_field.text().strip(), self._date_field.text().strip()
        same_capture = self._queue_seq == self._capture_seq
        if not pid:
            return "unsure" if staged_pid or not same_capture else ""
        if not staged_pid:
            return "" if same_capture else "unsure"
        if staged_pid.upper() != pid.upper():
            if same_capture:
                return "changed"
            return "unsure" if _pid_core(staged_pid) == _pid_core(pid) else "other"
        return "unsure" if not same_capture and staged_date and date and staged_date != date else ""

    def _show_case_conflict(self) -> None:
        conflict = self._case_conflict()
        if conflict == "changed":
            assert self._queue_case is not None
            self._set_error(
                f"暫存的 {len(self._queue)} 筆病灶是以病歷號 {self._queue_case[0]} 加入，目前改為 "
                f"{self._pid_field.text().strip()}。加入或傳送前須確認。",
                relayout=False,
            )
            self._case_error = True
        elif conflict == "other":
            staged_pid = self._queue_case[0] if self._queue_case else ""
            self._set_error(
                f"暫存的 {len(self._queue)} 筆病灶屬於病歷號 {staged_pid}，不是目前的 "
                f"{self._pid_field.text().strip()}。請重新開啟該病人後傳送，或先清空暫存。",
                relayout=False,
            )
            self._case_error = True
        elif self._case_error:
            self._set_error("", relayout=False)

    def _staged_case_confirmed(self) -> bool:
        """Asked before staged findings are joined by another one or sent."""
        self._complete_staged_case()
        conflict = self._case_conflict()
        if not conflict:
            return True
        if conflict == "other":
            self._show_case_conflict()
            self._set_footer_status("暫存病灶屬於其他病人，已攔截", "danger")
            if self.isVisible():
                self._fit_and_position(preserve_pos=True)
            return False
        pid = self._pid_field.text().strip()
        if not pid:
            self._ask_for_pid()
            return False
        assert self._queue_case is not None
        staged_pid, staged_date = self._queue_case
        now = f"目前是病歷號 {pid}（{self._date_field.text().strip() or '攝影日期未辨識'}）。"
        if not staged_pid:
            staged = "加入時沒有讀到病歷號，"
        elif staged_pid.upper() != pid.upper():
            staged = f"加入時是病歷號 {staged_pid}（{staged_date or '攝影日期未辨識'}），"
        else:
            staged = f"攝影日期是 {staged_date}，"
        seq = self._capture_seq
        answer = QMessageBox.question(
            self, "確認暫存病灶的病人",
            f"暫存的 {len(self._queue)} 筆病灶{staged}{now}"
            + "\n\n確定這些病灶都屬於目前的病人與檢查嗎？"
            + ("" if conflict != "changed" else "\n只有在更正讀錯的病歷號時才選「是」。"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if (
            answer != QMessageBox.StandardButton.Yes
            or seq != self._capture_seq
            or pid != self._pid_field.text().strip()  # read or typed while the question was open
        ):
            return False
        self._bind_staged_case()
        self._render_queue(relayout=False)
        return True

    def _ask_for_pid(self) -> None:
        self._set_error("請等待病歷號辨識完成" if self._ocr_pending else "請確認並填入病歷號")
        self._pid_error = True
        self._pid_field.edit.setFocus()

    def _add_to_queue(self) -> None:
        f = self._collect_current_finding()
        missing = validate_finding(f)
        if missing:
            self._set_error("尚缺欄位: " + ", ".join(missing))
            self._set_footer_status("請補齊必要欄位", "danger")
            return
        if not self._staged_case_confirmed():
            return
        self._queue.append(f)
        self._bind_staged_case()  # from now on, not only from the next capture
        self._render_queue(relayout=False)
        self._reset_current_fields(keep_side=True, relayout=False)
        self._set_footer_status(f"已加入暫存（目前共 {len(self._queue)} 筆）", "success")
        if self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _send_to_clipboard(self) -> None:
        if self._sending:
            self._set_footer_status("上一次傳送尚未結束，請稍候", "warning")
            return
        findings_to_send = list(self._queue)
        has_current = False
        if self._has_any_current_input() or not findings_to_send:
            cur = self._collect_current_finding()
            missing = validate_finding(cur)
            if missing:
                self._set_error("目前病灶尚缺欄位: " + ", ".join(missing))
                self._set_footer_status("傳送未完成", "danger")
                return
            findings_to_send.append(cur)
            has_current = True
        # The right PC compares only the chart number sent along, which is the current one
        if not self._staged_case_confirmed():
            return

        typed_pid = self._pid_field.text().strip()
        # A blank PID bypasses the single-tab mismatch check in the extension.
        if not typed_pid and (self._ocr_pending or self._pid_detected):
            self._ask_for_pid()
            return
        if not typed_pid:
            seq = self._capture_seq
            answer = QMessageBox.question(
                self, "未取得病歷號",
                "無法核對病歷號，單一報告分頁可能直接寫入。已確認報告頁的病人正確，要繼續傳送嗎？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes or seq != self._capture_seq:
                return
        # The extension treats every transmitted PID as eligible for automatic tab matching.
        payload = encode_payload(
            findings_to_send,
            study_date=self._date_field.text() or None,
            pid_candidates=[typed_pid] if typed_pid else None,
        )

        cfg = self._get_config()
        transport = str(cfg.get("transport") or "serial_then_clipboard")
        before = self._batch
        if before is not None and payload_content(before.payload) == payload_content(payload):
            batch, before = before, None  # the same once more
            batch.findings, batch.current, batch.capture = findings_to_send, has_current, self._capture_seq
        else:
            batch = _Batch(payload, findings_to_send, has_current, self._capture_seq)
            if before is not None and before.state not in _MAY_BE_ADDED:
                before = None
        batch.port_setting = str(cfg.get("serial_port") or "auto")
        batch.fallback = transport == "serial_then_clipboard"
        if transport in ("serial_then_clipboard", "serial"):
            self._send_by_com(batch, before)
        elif before is None or self._second_batch_confirmed():
            self._send_by_clipboard(batch, f"已複製 {len(batch.findings)} 筆病灶，右側程式將自動接收")

    def _send_by_com(self, batch: _Batch, instead_of: _Batch | None) -> None:
        """The answer may take as long as RIS does, so another thread waits for it."""
        self._stop_following()
        batch.instead_of = instead_of
        self._batch, self._sending = batch, True
        self._attempt += 1
        attempt, answer, done = self._attempt, [], threading.Event()

        def work() -> None:
            try:
                result = self._serial_sender.send_payload(
                    batch.payload,
                    port_setting=batch.port_setting,
                    previous=instead_of.payload_id if instead_of is not None else "",
                    on_received=lambda: self._emit(self._arrived, attempt),
                )
            except Exception as exc:  # nobody knows how far it got
                result = SerialSendResult(False, "unconfirmed", message=f"傳送錯誤（{type(exc).__name__}）")
            answer.append(result)
            done.set()
            self._emit(self._answered, attempt, result)

        threading.Thread(target=work, daemon=True, name="MammoSendFindings").start()
        if done.wait(_QUICK_ANSWER_S):
            self._on_answered(attempt, answer[0])
            return
        self._set_footer_status("傳送中，等待右機回覆…", "accent")
        if batch.current:
            # The next capture empties the fields. Staged, the finding stays until it has been added
            self._queue.append(batch.findings[-1])
            self._bind_staged_case()
            batch.current = False
            self._reset_current_fields(keep_side=True, relayout=False)
        self._render_queue(relayout=False)
        self._lock_staged(True)
        if self.isVisible():
            self._fit_and_position(preserve_pos=True)

    @staticmethod
    def _emit(signal: Any, *args: object) -> None:
        try:
            signal.emit(*args)
        except RuntimeError:
            pass  # the window is gone, the program is ending

    def _lock_staged(self, locked: bool) -> None:
        """What is on its way is neither sent twice nor taken away meanwhile."""
        for widget in (self._send_btn, self._clear_q_btn, self._queue_list):
            widget.setEnabled(not locked)

    def _on_arrived(self, attempt: int) -> None:
        if self._sending and attempt == self._attempt:
            self._set_footer_status("右機已收到，正在核對病歷號…", "accent")

    def _on_answered(self, attempt: int, result: SerialSendResult) -> None:
        batch = self._batch
        if not self._sending or attempt != self._attempt or batch is None:
            return  # taken already
        self._sending = False
        self._lock_staged(False)
        before, batch.instead_of = batch.instead_of, None
        count = len(batch.findings)
        if result.status == "applied":
            self._added(batch, f"已透過序列線 ({result.port}) 傳送 {count} 筆病灶至右機")
        elif result.status == "previous_applied" and before is not None:
            self._added(before, "右機已套用上一次傳送的病灶", more=True)
            self._say_problem(
                batch, "上一次傳送的病灶其實已在右機套用，已從暫存移除。修改後的內容沒有傳送，以免重複。"
                "請核對右機報告，再刪除重複的部分或傳送其餘病灶。", "修改後的內容尚未傳送",
            )
        elif result.status == "previous_unknown" and before is not None:
            self._batch = before
            # An older right PC cannot tell; it held them back the last time it said anything
            if before.state == "mismatch" or (
                batch.capture == self._capture_seq and self._second_batch_confirmed()
            ):
                self._send_by_com(batch, None)
            else:
                self._say_problem(batch, "上一次傳送的結果尚未確認，修改後的內容沒有傳送。請先核對右機報告。", "傳送未完成")
                self._follow()
        elif result.status == "mismatch":
            self._held_back(batch, result)
            self._follow()
        elif result.status == "pending":
            batch.state = "pending"
            self._say_problem(
                batch, "右機已收到這些病灶，但尚未回覆是否套用。請看右機畫面；再次傳送相同內容不會重複加入。",
                "右機尚未回覆結果", "warning",
            )
            self._follow()
        elif result.status == "unconfirmed":
            self._not_confirmed(batch, result)
            self._follow()
        elif batch.fallback and result.fallback_needed:
            if before is not None:
                self._batch = before
                if batch.capture != self._capture_seq or not self._second_batch_confirmed():
                    self._say_problem(batch, "序列線未連線，修改後的內容沒有傳送。請先核對右機報告。", "傳送未完成")
                    self._follow()
                    return
            self._send_by_clipboard(batch, f"已複製 {count} 筆病灶至剪貼簿（未偵測到序列線）")
        else:
            offline = result.status == "offline"
            if offline and before is not None:
                self._batch = before  # still open; this one never left
            elif not offline:
                batch.state = "refused"
            self._say_problem(
                batch, f"序列線傳送失敗：{result.message or result.error or '未偵測到右機'}",
                "序列線未連線" if offline else "右機未套用",
            )
            self._follow()

    def _send_by_clipboard(self, batch: _Batch, said: str) -> None:
        """Nobody answers there, so this is taken for sent."""
        self._stop_following()
        self._batch = batch
        try:
            set_clipboard_text(batch.payload)
        except Exception as exc:
            self._say_problem(batch, f"寫入剪貼簿失敗: {exc}", "寫入剪貼簿失敗")
            return
        self._added(batch, said)

    def _held_back(self, batch: _Batch, result: SerialSendResult) -> None:
        batch.state = "mismatch"
        self._say_problem(
            batch, result.message or f"右機 RIS 病歷號不符（RIS: {result.ris_pid}）", "右機病歷號不符，已攔截"
        )

    def _not_confirmed(self, batch: _Batch, result: SerialSendResult) -> None:
        """They may have arrived. Nothing is taken for sent: they stay staged until the right PC says so
        or the user has looked."""
        batch.state = "unconfirmed"
        where = ""
        if batch.fallback:
            try:
                set_clipboard_text(batch.payload)  # the same id: added once, whichever way it arrives
                batch.on_clipboard = True
                where = "，已另外放上剪貼簿"
            except Exception:
                where = "，也無法寫入剪貼簿"
        self._say_problem(
            batch, f"{result.message or '右機沒有回覆'}，無法確認是否收到{where}。請看右機報告："
            "已出現這些病灶請按「清空」或「清除」，未出現請再傳送一次（內容不變就不會重複加入）。",
            "右機未確認收到", "warning",
        )

    def _follow(self) -> None:
        """Hear of what the physician does with them on the right PC, or of a lost answer."""
        batch = self._batch
        self._stop_following()
        if batch is None or batch.state not in _MAY_BE_ADDED:
            return
        rid = batch.payload_id
        self._stop_following = self._serial_sender.follow_payload(
            rid, lambda state: self._emit(self._followed, rid, state), port_setting=batch.port_setting
        )

    def _on_followed(self, rid: str, result: SerialSendResult) -> None:
        batch = self._batch
        if self._sending or batch is None or batch.payload_id != rid:
            return
        if result.status == "applied":
            self._added(batch, f"右機已套用先前傳送的 {len(batch.findings)} 筆病灶")
        elif result.status == "mismatch" and batch.state != "mismatch":
            self._held_back(batch, result)
        elif result.status == "dropped":
            self._forget_batch()  # sent again they are new ones, also for a clipboard that still has these
            self._say_problem(batch, "右機已略過這些病灶，沒有套用。", "右機未套用")
        elif result.status == "unknown" and not batch.on_clipboard:
            batch.state = "new"
            self._stop_following()
            self._say_problem(batch, "右機沒有收到這些病灶，或已重新啟動。請核對右機後再傳送。", "右機未套用")

    def _added(self, batch: _Batch, said: str, *, more: bool = False) -> None:
        """The right PC has these findings, so they are not staged any more. Whatever was entered since
        stays. `more`: there is something else to be said."""
        self._stop_following()
        self._batch = None
        rest = list(batch.findings)
        for finding in batch.findings:
            if finding in self._queue:
                self._queue.remove(finding)
                rest.remove(finding)
        if batch.capture == self._capture_seq and (
            rest == [self._collect_current_finding()] if rest else not self._has_any_current_input()
        ):
            self._reset_current_fields(keep_side=False, relayout=False)
        self._set_error("", relayout=False)
        self._render_queue(relayout=False)
        self._set_footer_status(said, "success")
        if not self.isVisible():
            self._notify(said, False)
            return
        self._fit_and_position(preserve_pos=True)
        if not more and not self._queue and not self._has_any_current_input():
            capture = self._capture_seq
            QTimer.singleShot(900, lambda: self._hide_when_done(capture))

    def _forget_batch(self) -> None:
        """The user has given the findings up or has seen them on the right PC."""
        if not self._sending:
            self._stop_following()
            self._batch = None

    def _hide_when_done(self, capture: int) -> None:
        if capture == self._capture_seq and not self._queue and not self._has_any_current_input():
            self.hide()

    def _say_problem(self, batch: _Batch, text: str, status: str, tone: str = "danger") -> None:
        self._set_error(text if batch.capture == self._capture_seq else f"先前傳送的病灶：{text}")
        self._set_footer_status(status, tone)
        if not self.isVisible():
            self._notify(f"病灶傳送：{status}。請開啟輸入視窗查看暫存病灶。", True)

    def _second_batch_confirmed(self) -> bool:
        """The right PC cannot tell changed findings from additional ones."""
        capture = self._capture_seq
        answer = QMessageBox.question(
            self, "上一次傳送的結果尚未確認",
            "右機可能已加入上一次傳送的病灶。這次的內容已修改，會另外加入，右機可能出現重複的病灶。"
            "\n\n請先看右機報告。確定右機沒有上一次的病灶，要傳送嗎？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes and capture == self._capture_seq

    def _remove_queue_item(self, idx: int) -> None:
        if 0 <= idx < len(self._queue):
            self._queue.pop(idx)
            self._render_queue()

    def _clear_queue(self) -> None:
        self._forget_batch()
        self._queue.clear()
        self._render_queue()

    def _render_queue(self, *, relayout: bool = True) -> None:
        if not self._queue:
            self._queue_case = None
        staged_pid = self._queue_case[0] if self._queue_case else ""
        self._queue_title.setText(
            f"暫存病灶 ({len(self._queue)})" + (f"　PID {staged_pid}" if staged_pid else "")
        )
        self._show_case_conflict()
        self._clear_layout_widgets(self._queue_list_lay)
        if not self._queue:
            self._clear_q_btn.hide()
            self._queue_list.hide()
            self._queue_empty_lbl.show()
        else:
            self._clear_q_btn.show()
            self._queue_empty_lbl.hide()
            self._queue_list.show()
            t = get_theme(self._theme)
            for idx, item in enumerate(self._queue):
                row = QFrame(self._queue_list)
                row.setObjectName("LogRow")
                row.setProperty("last", "true" if idx == len(self._queue) - 1 else "false")
                rl = QHBoxLayout(row)
                rl.setContentsMargins(10, 5, 8, 5)
                rl.setSpacing(8)

                badge = RsBadge(f"#{idx + 1}", tone="neutral", mono=True, parent=row)
                rl.addWidget(badge)
                side = str(item.get("side") or "")
                if side in _SIDE_LABELS:
                    side_badge = RsBadge(_SIDE_LABELS[side], tone=side.lower(), parent=row)
                else:
                    side_badge = RsBadge("雙側" if side == "Multiple, Bilateral" else "單側多發", parent=row)
                side_badge.setProperty("large", "true")
                rl.addWidget(side_badge)

                lbl = QLabel(summarize_finding(item), row)
                lbl.setObjectName("LogText")
                lbl.setWordWrap(True)
                rl.addWidget(lbl, 1)

                rm = QToolButton(row)
                rm.setProperty("variant", "icon")
                rm.setIcon(make_lucide_icon("close", t["text_secondary"], 12))
                rm.setIconSize(QSize(12, 12))
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.clicked.connect(lambda _chk=False, i=idx: self._remove_queue_item(i))
                rl.addWidget(rm)

                self._queue_list_lay.addWidget(row)

        if relayout and self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _set_error(self, text: str, *, relayout: bool = True) -> None:
        self._pid_error = self._case_error = False
        self._error_banner.set_message(text)
        if relayout and self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _set_footer_status(self, text: str, tone: str = "accent") -> None:
        self._status_lbl.setText(text)
        self._status_dot.set_status(tone, self._theme)

    def _select_pid(self, pid: str) -> None:
        self._pid_field.setText(pid)
        self._on_pid_edited()

    def _on_pid_edited(self) -> None:
        self._pid_user_edited = True
        if self._pid_error and self._pid_field.text().strip():
            self._set_error("")
        self._update_pid_badge(self._pid_field.text())
        self._show_case_conflict()
        self._compare_with_ris(typing=True)

    # --- what the right PC says about this patient ---
    def _right_pc_knows(self, what: str) -> bool:
        knows = getattr(self._serial_sender, "knows", None)  # a sender may be able to send only
        return knows is not None and knows(what)

    def _compare_with_ris(self, *, typing: bool = False) -> None:
        """Early, so that nobody enters findings for another patient than the one in RIS. Sending is still
        checked by the right PC."""
        self._ris_check.look(self._pid_field.text(), self._date_field.text(), typing=typing)

    def _show_ris_view(self, view: RisView) -> None:
        self._ris_banner.set_message(view.problem)
        self._draft_lbl.setText(f"助理備稿（僅供參考，不會填入病灶）\n{view.draft}" if view.draft else "")
        self._draft_lbl.setVisible(bool(view.draft))
        self._warn_of_removed_side()
        if self.isVisible():
            self._fit_and_position(preserve_pos=True)

    def _warn_of_removed_side(self) -> None:
        self._draft_banner.set_message(self._ris_check.view.side_problem(self._groups["side"].get()))

    def _update_pid_badge(self, pid_text: str) -> None:
        clean = pid_text.strip()
        if clean:
            self._pid_badge.setText(f"PID {clean}")
            self._pid_badge.set_tone("accent")
        else:
            self._pid_badge.setText("PID 未偵測")
            self._pid_badge.set_tone("warning")
        self._pid_badge.show()

    def _open_settings(self) -> None:
        self.hide()
        self._on_open_settings()
