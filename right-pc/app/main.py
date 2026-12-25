"""Entrypoint for Mammo Soon Right-PC Native Desktop App (tray + clipboard watcher + RIS bridge)."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from typing import Optional, Sequence

if __package__ in (None, ""):
    _APP_DIR = os.path.dirname(os.path.abspath(__file__))
    _RIGHT_PC_DIR = os.path.dirname(_APP_DIR)
    _REPO_ROOT = os.path.dirname(_RIGHT_PC_DIR)
    for _p in (_RIGHT_PC_DIR, _REPO_ROOT):
        if _p not in sys.path:
            sys.path.insert(0, _p)

from app import __version__, handoff_progress
from app.config import DEFAULT_RADIOLOGIST, EXAM_NAME, data_dir, is_radiologist_allowed, load_config, save_config
from app.com_answers import CaseAnswers
from app.image_request import ImageRequester, ImageRequestService, no_com
from app import left_pc
from app.left_pc import LeftQuestion
from app.odt_exporter import generate_odt_bytes
from app.report_generator import build_form_data, generate_birads_report
from app.stats_store import StatsStore
from bridge import mammo_ris_inject, ris_bridge_setup, ris_private_jre
from workstation.clipboard_win import get_clipboard_text
from workstation.link_health import skew_reminder, write_diagnostics
from workstation.schema import PAYLOAD_PREFIX, decode_payload_meta, payload_key
from workstation.serial_link import SerialReceiverManager

APP_TITLE = "Mammo Soon Right-PC"
MUTEX_NAME = "Local\\MammoSoonRightApp"
SHOW_EVENT_NAME = "Local\\MammoSoonRightShowEvent"
ERROR_ALREADY_EXISTS = 183
# RIS may take 3 s to answer, then a search attempt and the cancel wait for COM and the clipboard
QUIT_WAIT_S = 12.0
IMAGE_WARNING_READ = "已人工核對，關閉提醒"
# A temp-save in RIS answers within 40 s (ris_staging.STAGE_TIMEOUT), then its receipt goes to the NAS
QUIT_STAGE_WAIT_S = 60.0
QUIT_STAGE_UNCONFIRMED = "結束前 RIS 自動暫存仍未回覆，結果待確認，請回查 RIS 原單，勿重複暫存"
QUIT_UNCONFIRMED = "結束前未能確認左機已取消叫片，左機可能仍會開啟上一筆影像，請核對左機病人"


def _set_dpi_aware() -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(1)
    except Exception:
        pass


def _resolve_icon_path() -> Optional[str]:
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "assets", "mammo_soon.ico"))
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "assets", "mammo_soon.ico"))
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates.append(os.path.join(repo_root, "workstation", "mammo_soon.ico"))
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def _settings_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def install_ris_agent() -> str:
    """Install/update the agent where this install keeps it; private mode never elevates."""
    if ris_bridge_setup.ris_private_jre_enabled(_settings_dir()):
        return ris_private_jre.install_private_agent(ris_bridge_setup.bundled_jar_path())
    return ris_bridge_setup.summarize(ris_bridge_setup.install_all())


def record_unconfirmed_cancel(text: str) -> None:
    """One line per time the program ended without knowing what the workstation does. No patient data."""
    try:
        path = data_dir() / "image-request-warnings.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as out:
            out.write(f"{datetime.now().isoformat(timespec='seconds')} v{__version__} {'；'.join(text.splitlines())}\n")
    except OSError:
        pass


def describe_image_warnings(warnings: Sequence[str]) -> str:
    """Each one once, however often it was given meanwhile."""
    return "\n".join(f"{text}（{n} 次）" if n > 1 else text for text, n in Counter(warnings).items())


def _message_box(text: str, error: bool = False) -> None:
    if sys.platform != "win32":
        sys.stderr.write(text + "\n")
        return
    flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
    ctypes.windll.user32.MessageBoxW(None, text, APP_TITLE, flags | 0x10000)  # MB_SETFOREGROUND


def launch_private_ris(shortcut: str, expect_href: Optional[str] = None) -> int:
    """Open RIS on the private JRE (desktop launcher "<RIS>（Mammo Soon）")."""
    try:
        ris_private_jre.launch(shortcut, ris_bridge_setup.bundled_jar_path(), expect_href=expect_href)
    except ris_private_jre.PrivateRisError as exc:
        _message_box(f"無法以私人 JRE 開啟 RIS：\n{exc}", error=True)
        return 1
    except Exception as exc:
        _message_box(f"無法以私人 JRE 開啟 RIS：\n{type(exc).__name__}: {exc}", error=True)
        return 1
    return 0


def _acquire_single_instance() -> tuple[Optional[int], bool]:
    if sys.platform != "win32":
        return None, False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None, False
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None, True
    return int(handle), False


def _signal_existing_instance() -> None:
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ev = kernel32.OpenEventW(0x0002, False, SHOW_EVENT_NAME)  # EVENT_MODIFY_STATE
        if ev:
            kernel32.SetEvent(ev)
            kernel32.CloseHandle(ev)
    except Exception:
        pass


def _make_fallback_tray_icon():
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(QColor("#0284C7"))
    p.setPen(QPen(QColor("#E0F2FE"), 2.5))
    p.drawRoundedRect(QRectF(2, 2, 60, 60), 16, 16)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor("#FFFFFF"), 3.4))
    p.drawEllipse(QRectF(14, 17, 19, 30))
    p.drawEllipse(QRectF(31, 17, 19, 30))
    p.end()
    return QIcon(pm)


def run_self_test(out_path: str | None = None) -> int:
    """Headless smoke check for packaged Right-PC exe (theme, ODT, BI-RADS text, stats, Qt UI)."""
    import tempfile
    import traceback

    try:
        os.environ.setdefault("QT_QPA_PLATFORM", "windows")
        from PySide6.QtWidgets import QApplication
        from app.ui_main_window import RightPcMainWindow

        app = QApplication.instance() or QApplication([])
        app.setStyle("Fusion")

        sample_finding = {
            "type": "mass",
            "side": "Rt",
            "quadrant": ["UOQ"],
            "depth": "middle third",
            "distance": "4.5",
            "size": "1.2",
            "shape": "oval",
            "margin": "spiculated",
            "density": "high density",
        }
        txt = generate_birads_report([sample_finding], {})
        assert "Right breast: A 1.2 cm, oval, spiculated, high density mass" in txt
        assert "ASSESSMENT: BI-RADS 0 - Incomplete." in txt

        pinfo = {
            "patientId": "0291880",
            "patientName": "測試病人",
            "nationalId": "A123456789",
            "foreignId": "",
            "birthDate": "1975-05-06",
            "examDate": "2026-12-15",
            "hospital": "醫療財團法人羅許基金會羅東博愛醫院",
            "radiologist": DEFAULT_RADIOLOGIST,
        }
        fd = build_form_data([sample_finding], {}, pinfo["birthDate"], pinfo["examDate"])
        odt_bytes = generate_odt_bytes([sample_finding], fd, pinfo)
        assert len(odt_bytes) > 10000

        with tempfile.TemporaryDirectory() as td:
            store = StatsStore(Path(td) / "stats.db")
            store.record_save(
                "0291880",
                accession_no="HX1",
                exam_date="2026-12-15",
                save_date="2026-12-15",
                finding_count=1,
            )
            assert store.get_today_and_session_counts("2026-12-15") == (1, 1)

            cfg = load_config(Path(td) / "cfg.json")
            win = RightPcMainWindow(
                config_getter=lambda: cfg,
                stats_store=store,
                ris_demographics_reader=lambda: {"ok": False, "bridgeRunning": False, "message": "offline"},
            )
            win.close()
            win.deleteLater()
            app.processEvents()
            del win, store

        output = f"Mammo Soon Right-PC v{__version__} ({EXAM_NAME})\nSELF_TEST_OK"
        if out_path:
            Path(out_path).write_text(output + "\n", encoding="utf-8")
        if sys.stdout is not None:
            try:
                print(output)
            except Exception:
                pass
        return 0
    except Exception as exc:
        err_out = f"Mammo Soon Right-PC v{__version__} ({EXAM_NAME})\nSELF_TEST_FAILED: {exc}\n{traceback.format_exc()}"
        if out_path:
            try:
                Path(out_path).write_text(err_out, encoding="utf-8")
            except Exception:
                pass
        if sys.stderr is not None:
            try:
                sys.stderr.write(err_out)
                sys.stderr.flush()
            except Exception:
                pass
        return 1


class RightPcController:
    """Tray-resident controller hosting RightPcMainWindow, clipboard watcher, and RIS auto-sync."""

    _closing = False   # nothing new is started or accepted
    _quitting = False  # by quit(), which ends the event loop itself
    _ended = False  # quit() got to its end: COM is closed and nothing is left to say
    _quit_timer = None
    _handoff_poller = None
    _handoff_board = None
    _assistant_window = None  # may have a RIS temp-save under way
    _image_box = None  # the warnings of the image service that wait for the user
    _serial_mgr = None
    _left_box = None  # findings left on the workstation when a report was written
    _told_of_old_left = _told_of_clocks = False

    def __init__(self, *, minimized: bool = False) -> None:
        from PySide6.QtCore import QObject, Qt, QTimer, Signal
        from PySide6.QtGui import QAction, QGuiApplication, QIcon
        from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

        class _UiBridge(QObject):
            priorStatus = Signal(str)
            priorClosed = Signal(bool)
            payloadReceived = Signal(str, str, object)
            imageStatus = Signal(str, bool)
            leftAnswered = Signal(object, object)  # what to do with them, and the answers of the workstation
            reportWanted = Signal()  # by the hotkey on the workstation

        _set_dpi_aware()
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )

        self.qt_app = QApplication(sys.argv)
        self.qt_app.setStyle("Fusion")
        self.qt_app.setQuitOnLastWindowClosed(False)

        self.config = load_config()
        self.stats = StatsStore()
        if ris_bridge_setup.ris_private_jre_enabled(_settings_dir()):
            mammo_ris_inject.AGENT_PROCESS_GUARD = ris_private_jre.agent_process_problem

        from app.ui_main_window import RightPcMainWindow

        self.window = RightPcMainWindow(
            config_getter=lambda: self.config,
            stats_store=self.stats,
            on_config_changed=self._on_config_saved,
        )
        ico_path = _resolve_icon_path()
        self._tray_icon = QIcon(ico_path) if ico_path else _make_fallback_tray_icon()
        self.window.setWindowIcon(self._tray_icon)

        self._last_clip_seq: int = -1
        self._clip_done_seq: int = -1  # last clipboard change this app has finished looking at
        self._last_payload_key: str = ""
        self._ris_bridge_status = "檢查中..."

        # Tray setup
        self.tray = QSystemTrayIcon(self._tray_icon, self.qt_app)
        self.tray.setToolTip(f"{APP_TITLE} v{__version__}")

        menu = QMenu()
        hdr_act = QAction(f"{APP_TITLE} v{__version__}", menu)
        hdr_act.setEnabled(False)
        menu.addAction(hdr_act)
        menu.addSeparator()

        open_act = QAction("開啟報告視窗", menu)
        open_act.triggered.connect(self.show_window)
        menu.addAction(open_act)

        from app.benign_hotkey import BenignHotkey

        self._benign_dialog = None
        self._benign_key = BenignHotkey(self.qt_app, self._open_benign)
        menu.addAction("乳攝報告 · BI-RADS 0 / 1 / 2…").triggered.connect(self._open_benign)
        self._benign_toggle = menu.addAction("啟用乳攝報告全域熱鍵 Ctrl+S")
        self._benign_toggle.setCheckable(True)
        self._benign_toggle.triggered.connect(self._toggle_benign)

        self._handoff_action = QAction("協作清單…", menu)
        self._handoff_action.triggered.connect(self._open_handoff_board)
        menu.addAction(self._handoff_action)

        assistant_act = QAction("助理備稿視窗…", menu)
        assistant_act.triggered.connect(self._open_assistant_handoff)
        menu.addAction(assistant_act)

        self._prior_action = QAction("舊片同步…", menu)
        self._prior_action.triggered.connect(self._open_priors)
        menu.addAction(self._prior_action)

        image_menu = menu.addMenu("PACS 自動換病例號")
        self._image_status = image_menu.addAction("未啟用")
        self._image_status.setEnabled(False)
        image_menu.addSeparator()
        self._image_toggle = image_menu.addAction("RIS 換到乳攝檢單時通知左機開片")
        self._image_toggle.setCheckable(True)
        self._image_toggle.triggered.connect(self._toggle_images)
        self._image_again = image_menu.addAction("重送目前檢單")
        image_menu.addSeparator()
        image_menu.addAction("立即停止左機自動換片").triggered.connect(lambda _=False: self._stop_left())

        stats_act = QAction("篩檢統計查詢", menu)
        stats_act.triggered.connect(self._open_stats)
        menu.addAction(stats_act)

        test_ris_act = QAction("測試 RIS 連線", menu)
        test_ris_act.triggered.connect(self._test_ris_popup)
        menu.addAction(test_ris_act)

        self._left_status = QAction("左機：未連線", menu)
        self._left_status.setEnabled(False)
        menu.addAction(self._left_status)

        serial_act = QAction("查看序列埠連線狀態", menu)
        serial_act.triggered.connect(self._serial_status_popup)
        menu.addAction(serial_act)

        diagnose_act = QAction("匯出連線診斷檔（不含病人資料）", menu)
        diagnose_act.triggered.connect(lambda _=False: self._export_diagnostics())
        menu.addAction(diagnose_act)

        repair_act = QAction("安裝／修復 Java RIS 外掛", menu)
        repair_act.triggered.connect(self._repair_java_popup)
        menu.addAction(repair_act)

        if ris_bridge_setup.ris_private_jre_enabled(_settings_dir()):
            launcher_act = QAction("建立 RIS 私人捷徑（免系統管理員）", menu)
            launcher_act.triggered.connect(self._create_ris_launchers)
            menu.addAction(launcher_act)

        menu.addSeparator()
        quit_act = QAction("結束", menu)
        quit_act.triggered.connect(self.quit)
        menu.addAction(quit_act)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        if self.config.get("benign_hotkey"):
            self._toggle_benign(True)

        # Timers: clipboard watch (450 ms) & RIS status poll (2.5 s)
        self._clip_timer = QTimer(self.qt_app)
        self._clip_timer.timeout.connect(self._poll_clipboard)
        self._clip_timer.start(450)

        self._ris_timer = QTimer(self.qt_app)
        self._ris_timer.timeout.connect(self.window.poll_ris_status_light)
        self._ris_timer.start(2500)

        from app.ui_handoff_board import HandoffBoardPoller

        self._handoff_poller = HandoffBoardPoller(self.qt_app, interval_ms=5000)
        self._handoff_poller.updated.connect(
            self._on_handoff_board_updated, Qt.ConnectionType.QueuedConnection
        )
        self._handoff_poller.notify.connect(
            lambda msg: self.tray.showMessage(APP_TITLE, msg),
            Qt.ConnectionType.QueuedConnection,
        )
        self._handoff_poller.start()

        # Single-instance wake event listener
        self._show_event_handle = None
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateEventW.restype = wintypes.HANDLE
            self._show_event_handle = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
            self._wake_timer = QTimer(self.qt_app)
            self._wake_timer.timeout.connect(self._check_wake_event)
            self._wake_timer.start(250)

        if ris_bridge_setup.ris_agent_auto_install_enabled(_settings_dir()):
            threading.Thread(target=self._ris_bridge_install_loop, daemon=True).start()

        self._ui_bridge = _UiBridge(self.qt_app)
        self._ui_bridge.priorStatus.connect(self._prior_action.setText)
        self._ui_bridge.priorClosed.connect(self._priors_closed, Qt.ConnectionType.QueuedConnection)
        self._refresh_priors()
        self._ui_bridge.payloadReceived.connect(self._handle_serial_payload_ui)
        self._serial_mgr = SerialReceiverManager(
            self._on_serial_payload_bg,
            port_setting=str(self.config.get("serial_port") or "auto"),
            payload_state=self._payload_state,
            order_state=lambda: self._image_service.order_state,
            answers=self._com_answers(),
        )
        self._ui_bridge.imageStatus.connect(self._show_image_status)
        self._image_service = ImageRequestService(
            ImageRequester(
                self._send_search_by_com, self._clipboard_consumed, cancel_com=self._cancel_search_by_com,
                only_one_has=lambda request_id: self._serial_mgr.sent_to_one(request_id),
            ),
            self._ui_bridge.imageStatus.emit,
        )
        if self.config.get("serial_enabled", True):  # it answers for the image service from the start
            self._serial_mgr.start()
        self._ui_bridge.leftAnswered.connect(
            lambda done, answers: done(answers), Qt.ConnectionType.QueuedConnection
        )
        self._ui_bridge.reportWanted.connect(self._open_benign, Qt.ConnectionType.QueuedConnection)
        self.window.ask_screen = self._ask_screen
        self._left_timer = QTimer(self.qt_app)
        self._left_timer.timeout.connect(self._refresh_left)
        self._left_timer.start(1000)
        self._image_again.triggered.connect(self._image_service.send_again)
        self._apply_image_setting()

        if not minimized:
            self.show_window()

        self._QMessageBox = QMessageBox

    def _on_config_saved(self, new_cfg: dict) -> None:
        # Set from the tray menu only; the settings window may hold an older copy
        self.config = {**new_cfg, "auto_retrieval": self.config.get("auto_retrieval", False)}
        save_config(self.config)
        self._serial_mgr.reconfigure(
            bool(self.config.get("serial_enabled", True)),
            str(self.config.get("serial_port") or "auto"),
        )
        self._apply_image_setting()

    # --- automatic image retrieval on the workstation ---
    def _toggle_images(self, enabled: bool) -> None:
        self.config["auto_retrieval"] = bool(enabled)
        self._apply_image_setting()  # first: switching off must work also when saving does not
        try:
            save_config(self.config)
        except OSError:
            self.tray.showMessage("PACS 自動換病例號", "設定無法存檔，重新啟動後會恢復原設定。")

    def _apply_image_setting(self) -> None:
        on = self.config.get("auto_retrieval", False) is True
        if on:
            self._image_service.start()
        else:
            self._image_service.stop()
            self._image_status.setText("未啟用")
        self._image_toggle.setChecked(on)
        self._image_again.setEnabled(on)

    def _show_image_status(self, text: str, problem: bool) -> None:
        if self._image_service.running:
            self._image_status.setText(text)
        if self._closing:
            return  # quit() asks for the warnings nobody has acknowledged itself and waits for that
        if self._image_box is not None:
            self._show_image_warnings()  # one of them may have been answered meanwhile
        if problem:  # also after switching off: the last search may not have been called off
            self.tray.showMessage("PACS 自動換病例號", text)
            self._show_image_warnings()

    def _show_image_warnings(self) -> None:
        """Keep a window up until the user acknowledges what the image service warns of. A tray
        notification may be suppressed or replaced, and nobody can tell whether it was read.

        It stays in front but does not take the focus: somebody is typing a report."""
        from PySide6.QtCore import Qt

        warnings = self._image_service.warnings
        if not warnings:
            return
        if self._image_box is None:
            box = self._QMessageBox(self._QMessageBox.Icon.Warning, "PACS 自動換病例號", "")
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            box.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            box.setModal(False)
            # Not AcceptRole, which Qt makes the default button: Enter meant for the report must not
            # acknowledge it
            button = box.addButton(IMAGE_WARNING_READ, self._QMessageBox.ButtonRole.ActionRole)
            button.setAutoDefault(False)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _=False: self._image_warnings_read())
            self._image_box = box
        self._image_box_count = len(warnings)
        self._image_box.setText(describe_image_warnings(warnings))
        self._image_box.show()

    def _image_warnings_read(self) -> None:
        box, self._image_box = self._image_box, None
        if box is None:
            return  # closed by quit(), which shows them once more
        box.deleteLater()
        self._image_service.acknowledge(self._image_box_count)  # what came after the text was set stays
        self._show_image_warnings()

    def _close_image_box(self) -> None:
        """Without the user: this acknowledges nothing."""
        box, self._image_box = self._image_box, None
        if box is not None:
            box.hide()
            box.deleteLater()

    def _send_search_by_com(self, packet: str):
        """On the image service's thread."""
        if not self.config.get("serial_enabled", True):
            return no_com(packet)
        return self._serial_mgr.send_search(packet)

    def _cancel_search_by_com(self, request_id: str, by_clipboard: bool = False) -> str:
        """On the image service's thread."""
        if not self.config.get("serial_enabled", True):
            return "no_listener"
        return self._serial_mgr.cancel_search(request_id, by_clipboard)

    # --- the workstation, over COM ---
    def _com_answers(self) -> dict:
        """What the workstation may ask. On the threads that read the ports."""
        case = CaseAnswers()

        def is_open(msg, reply) -> None:
            reply(status=self._image_service.check_open(str(msg.get("id") or "")))

        def result(msg, reply) -> None:
            reply(status="ok")
            self._image_service.note_result(
                str(msg.get("id") or ""), str(msg.get("status") or ""), msg.get("check") is True
            )

        def window(_msg, reply) -> None:
            reply(status="closing" if self._closing else "ok")
            if not self._closing:
                self._ui_bridge.reportWanted.emit()  # opens the window and nothing else

        return {"open": is_open, "result": result, "case": case.case, "draft": case.draft, "window": window}

    def _ask_left(self, what: str, timeout_s: float, done=None, **fields) -> LeftQuestion:
        """`done(answers)` is called on the GUI thread."""
        manager = self._serial_mgr
        if manager is None or not self.config.get("serial_enabled", True):
            return LeftQuestion(None, what, timeout_s, done or (lambda _answers: None))
        told = (lambda answers: self._ui_bridge.leftAnswered.emit(done, answers)) if done is not None else (
            lambda _answers: None)
        return LeftQuestion(manager.ask, what, timeout_s, told, **fields)

    def _ask_screen(self, patient_id: str) -> LeftQuestion:
        return self._ask_left("screen", left_pc.SCREEN_ANSWER_S, pid=patient_id)

    def _refresh_left(self) -> None:
        enabled = bool(self.config.get("serial_enabled", True))
        peers = self._serial_mgr.peers() if enabled else []
        self._left_status.setText(left_pc.describe_left(peers, enabled))
        if self._closing:
            return
        if not self._told_of_old_left and any(left.peer.old for left in peers):
            self._told_of_old_left = True  # a reminder only: searches go on
            self.tray.showMessage(APP_TITLE, left_pc.OLD_LEFT)
        clocks = next(filter(None, (skew_reminder(left.skew_s) for left in peers)), "")
        if clocks and not self._told_of_clocks:
            self._told_of_clocks = True
            self.tray.showMessage(APP_TITLE, clocks)

    def _stop_left(self) -> None:
        """Only makes the workstation more careful. Receiving can be switched on again there alone."""
        self._ask_left("stop", left_pc.QUICK_ANSWER_S, self._left_stopped)

    def _left_stopped(self, answers) -> None:
        text, look = left_pc.describe_stop(answers)
        self.tray.showMessage("PACS 自動換病例號", text)
        if look:
            self._show_left_warning(text)

    def _show_left_warning(self, text: str) -> None:
        """Stays in front until closed, but holds up nothing and does not take the focus."""
        from PySide6.QtCore import Qt

        if self._left_box is not None:
            self._left_box.close()
        box = self._QMessageBox(self._QMessageBox.Icon.Warning, "左機", text)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        box.setModal(False)
        box.finished.connect(lambda _=0: setattr(self, "_left_box", None))
        self._left_box = box
        box.show()

    def _export_diagnostics(self) -> None:
        manager = self._serial_mgr
        try:
            path = write_diagnostics(
                data_dir(), "right", __version__, {port: s.snapshot() for port, s in manager.stats().items()},
                enabled=bool(self.config.get("serial_enabled", True)),
                workstations=[{"port": left.port, "version": left.peer.version, "state": left.peer.state}
                              for left in manager.peers()],
            )
        except OSError as exc:
            self._QMessageBox.warning(self.window, APP_TITLE, f"無法寫入診斷檔（{type(exc).__name__}）。")
            return
        self._QMessageBox.information(self.window, APP_TITLE, f"診斷檔已存到：\n{path}")

    def _clipboard_consumed(self, seq: int) -> bool | None:
        """On the image service's thread: has _poll_clipboard dealt with this clipboard change?"""
        if not self.config.get("auto_clipboard", True):
            return None
        return seq == self._clip_done_seq

    def _toggle_benign(self, enabled: bool) -> None:
        if self._benign_key.set_enabled(enabled):
            if self.config.get("benign_hotkey") != enabled:
                self.config["benign_hotkey"] = enabled
                save_config(self.config)
        else:
            self.tray.showMessage(APP_TITLE, "無法切換 Ctrl+S，請確認熱鍵是否被其他程式占用。")
        self._benign_toggle.setChecked(self._benign_key.registered)

    def _open_benign(self) -> None:
        from app.ui_benign import ScreeningDialog

        if self._closing:
            return
        self._poll_clipboard()
        state = mammo_ris_inject.read_ris_state(include_hash=True)
        case = self._exam_key(state)
        if not case or not state.get("reportFound"):
            self._close_screening()
            self._QMessageBox.warning(self.window, APP_TITLE, "請先在 RIS 開啟有病歷號與檢查單號的乳攝報告。")
            return
        if self._benign_dialog and self._benign_dialog.isVisible() and self._screening_case != case:
            self._close_screening()
        if self._route_structured(case):
            return
        if self._benign_dialog is None or not self._benign_dialog.isVisible():
            demo = mammo_ris_inject.read_ris_patient_demographics()
            if not self._on_screen(demo, case):
                self._QMessageBox.warning(self.window, APP_TITLE, "RIS 資料未能核對，請重新開啟。")
                return
            self._screening_case = case
            label = f"病歷號 {state['patientId']}   檢查單 {state['accessionNo']}"
            self._benign_dialog = ScreeningDialog(
                self.config.get("theme", "light"), label,
                lambda text: self._submit_screening(state, demo, text),
                order_name=demo.get("orderName", ""),
                exam_date=demo.get("examDate", ""),
            )
            self._benign_dialog.loader.load(demo["patientId"], mammo_ris_inject.order_accession(demo),
                                            demo.get("examDate", ""), demo.get("imageAccession", ""),
                                            bool(demo.get("screenAccession")))
        self._look_for_staged(self._benign_dialog, case[0])
        self._benign_dialog.showNormal()
        self._benign_dialog.raise_()
        self._benign_dialog.activateWindow()

    def _look_for_staged(self, dialog, pid) -> None:
        """Say in the dialog whether the workstation has findings that were not sent."""
        self._staged_look = look = object()

        def show(answers) -> None:
            if self._staged_look is look:  # not a late answer from before the window was opened again
                dialog.show_left(*left_pc.describe_staged(answers, pid))

        dialog.show_left("正在詢問左機有無未送出的病灶…", False)
        self._ask_left("status", left_pc.QUICK_ANSWER_S, show)

    @staticmethod
    def _exam_key(state):
        pid = mammo_ris_inject.normalize_pid(state.get("patientId"))
        acc = str(state.get("accessionNo") or "").strip()
        return (pid, acc) if state.get("ok") and pid and acc else None

    @staticmethod
    def _same_exam(a, b):
        """Same patient and order; the RIS row may give the PACS form of the screen's accession."""
        return bool(a and b and a[0] == b[0] and mammo_ris_inject.same_accession(a[1], b[1]))

    @classmethod
    def _on_screen(cls, demo, case):
        """Whether the reading of the worklist row is about exactly the order `case` on the RIS screen.

        A row of the patient's other order would bring that one's exam day, order name and draft.
        """
        key = cls._exam_key(demo)
        return bool(key and key[0] == case[0] and mammo_ris_inject.order_accession(demo) == case[1])

    @staticmethod
    def _same_order(now, opened, acc):
        """With proof of the order in hand, only that very order counts, not one with a similar accession."""
        if not now:
            return not opened
        return now["acc"] == acc and (not opened or all(now[k] == opened[k] for k in ("pid", "acc", "exam")))

    def _close_screening(self):
        if self._benign_dialog is not None:
            self._benign_dialog.reject()

    def _route_structured(self, case):
        if not self.window.has_structured_report():
            return False
        form = self.window.collect_patient_info()
        old_case = self._exam_key(dict(ok=True, patientId=form["patientId"], accessionNo=form["accessionNumber"]))
        if old_case and not self._same_exam(case, old_case) and not self.window._pending_payload:
            return False
        self._close_screening()
        self.window.position_and_show()
        return True

    def _submit_screening(self, original, demo, text):
        self._poll_clipboard()
        dialog = self._benign_dialog
        case = self._exam_key(original)
        if not dialog.isVisible() or self._route_structured(case):
            return False
        # Both are answered while RIS is read. Findings on the workstation only bring a warning, also when
        # nobody can tell; another patient on its screen is asked about before anything is written
        staged_left = self._ask_left("status", left_pc.QUICK_ANSWER_S)
        screen = self._ask_screen(original["patientId"])
        current = mammo_ris_inject.read_ris_patient_demographics()
        if (not self._on_screen(current, case) or current.get("examDate") != demo.get("examDate")
                or current.get("orderName") != demo.get("orderName")
                or not self._same_order(current.get("verifiedOrder"), demo.get("verifiedOrder"), original["accessionNo"])):
            self._close_screening()
            self._QMessageBox.warning(self.window, APP_TITLE, "RIS 檢查已變動，請重新開啟。")
            return False
        doctor = current.get("doctorName") or self.window.collect_patient_info()["radiologist"]
        if not is_radiologist_allowed(doctor) or not self.config.get("auto_ris_inject", True):
            self._QMessageBox.warning(dialog, APP_TITLE, "請確認醫師權限及 RIS 注入設定。尚未寫入。")
            return False
        if getattr(dialog, "prior_clash", ""):  # whatever role this computer has, see _claim_ris()
            self._QMessageBox.warning(dialog, APP_TITLE, dialog.prior_clash + "未注入。")
            return False
        on_screen = left_pc.screen_verdict(screen.wait(left_pc.SCREEN_ANSWER_S))
        if on_screen == "mismatch" and not (self._write_despite_screen(dialog) and dialog.isVisible()):
            return False
        if not self.window._claim_ris(dialog.loader, getattr(dialog, "current_prior_case", None), current, dialog):
            return False

        staged = handoff_progress.staged_texts(self.window._claimed_case)
        order = self.window._claimed_order

        def write(mode):
            self._poll_clipboard()
            if not dialog.isVisible() or self._route_structured(case):
                return None
            return mammo_ris_inject.inject_mammo_report(
                text, original["patientId"], mode=mode, expected_accession=original["accessionNo"],
                expected_existing_hash=original["existingHash"], **({"staged": staged} if staged else {}),
                **({"verified_order": order} if order else {}),
            )

        result = write("mammo_replace")
        if result is None:
            return False
        if not result.ok and result.error in mammo_ris_inject.CHOICE_ERRORS:
            mode = self.window._prompt_anchor_not_found(result.to_dict())
            if not mode or not dialog.isVisible() or self._route_structured(case):
                return False
            result = write(mode)
            if result is None:
                return False
        if not result.ok:
            told = result.message or result.error
            self._QMessageBox.warning(dialog, APP_TITLE,
                                      f"已執行寫入，結果待核對。{told}" if result.unconfirmed else told)
            return False
        if self.window._claimed_case:
            dialog._handoff_recorder.mark(*self.window._claimed_case, "sent")
        self._tell_written(staged_left.wait(left_pc.QUICK_ANSWER_S), original["patientId"], on_screen)
        return True

    def _write_despite_screen(self, dialog) -> bool:
        buttons = self._QMessageBox.StandardButton
        return self._QMessageBox.question(
            dialog, APP_TITLE, left_pc.SCREEN_MISMATCH + "\n\n仍要把這份報告寫入 RIS 嗎？",
            buttons.Yes | buttons.No, buttons.No,
        ) == buttons.Yes

    def _tell_written(self, left, pid, on_screen) -> None:
        """The report is in RIS. What the workstation says about it comes with that, and holds up nothing."""
        text, warning = left_pc.describe_staged(left, pid)
        notes = ["已寫入 RIS，請確認後自行存檔。"]
        if warning or left_pc.staged_unknown(left):
            notes.append(text)
        if left and on_screen != "match":
            notes.append("左機畫面上的病人未能核對。" if on_screen == "unsure" else left_pc.SCREEN_MISMATCH)
        self.tray.showMessage(APP_TITLE, "\n".join(notes))
        if warning:
            self._show_left_warning("BI-RADS 1/2 報告已寫入 RIS。" + text)

    def show_window(self) -> None:
        if self._closing:
            return
        self.window.position_and_show()
        self.window.sync_from_ris(load_server_if_new=False)

    def _open_stats(self) -> None:
        self.show_window()
        self.window.open_stats_dialog()

    def _on_handoff_board_updated(self, board_obj, _ok_time: str, err: str) -> None:
        if board_obj is not None and board_obj.imported:
            ready = len(board_obj.ready_keys())
            suffix = "（資料可能過期）" if err else ""
            self._handoff_action.setText(f"協作清單（待判讀 {ready}）…{suffix}")
            self.tray.setToolTip(f"{APP_TITLE} v{__version__}｜可判讀 {ready} 筆{suffix}")
        elif err:
            self._handoff_action.setText("協作清單（斷線）…")
            self.tray.setToolTip(f"{APP_TITLE} v{__version__}｜協作清單斷線")
        else:
            self._handoff_action.setText("協作清單（尚未匯入名單）…")
            self.tray.setToolTip(f"{APP_TITLE} v{__version__}")

    def _open_handoff_board(self) -> None:
        from app.ui_handoff_board import HandoffBoardDialog

        if self._closing:
            return
        if self._handoff_board is None:
            self._handoff_board = HandoffBoardDialog(self.window, poller=self._handoff_poller)
        self._handoff_board.showNormal()
        self._handoff_board.raise_()
        self._handoff_board.activateWindow()

    def _open_assistant_handoff(self) -> None:
        from app.ui_assistant_handoff import AssistantHandoffWindow

        if self._closing:
            return
        if self._assistant_window is None:
            self._assistant_window = AssistantHandoffWindow(self.window)
        self._assistant_window.showNormal()
        self._assistant_window.raise_()
        self._assistant_window.activateWindow()

    def _refresh_priors(self):
        from bridge import prior_sync

        self._prior_action.setText("舊片同步…（載入中）")

        def worker():
            try:
                folder = prior_sync.configured_folder()
                status = f"索引 {len(prior_sync.index(folder))} 筆" if folder else "未設定"
            except (OSError, ValueError):
                status = "無法讀取，請檢查資料夾"
            self._ui_bridge.priorStatus.emit(f"舊片同步…（{status}）")

        threading.Thread(target=worker, daemon=True).start()

    def _open_priors(self):
        self._prior_action.setEnabled(False)

        def worker():
            args = [sys.executable]
            if not getattr(sys, "frozen", False):
                args.append(os.path.abspath(__file__))
            try:
                subprocess.run(args + ["--prior-sync"], check=True,
                               env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.CalledProcessError):
                self._ui_bridge.priorClosed.emit(False)
            else:
                self._ui_bridge.priorClosed.emit(True)

        threading.Thread(target=worker, daemon=True).start()

    def _priors_closed(self, ok):
        self._prior_action.setEnabled(True)
        self._refresh_priors()
        if not ok:
            self._QMessageBox.warning(self.window, APP_TITLE, "無法啟動舊片同步。")

    def _on_tray_activated(self, reason) -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def _check_wake_event(self) -> None:
        if not self._show_event_handle:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if kernel32.WaitForSingleObject(self._show_event_handle, 0) == 0:
            self.show_window()

    def _poll_clipboard(self) -> None:
        if not self.config.get("auto_clipboard", True):
            return
        seq = -1
        if sys.platform == "win32":
            try:
                seq = int(ctypes.windll.user32.GetClipboardSequenceNumber())
                if seq == self._last_clip_seq:
                    return
                self._last_clip_seq = seq
            except Exception:
                pass
        try:
            txt = get_clipboard_text()
        except Exception:
            # Held open by another program: look at the same change again next time
            self._last_clip_seq = -1
            return
        try:
            self._take_clipboard_text(txt)
        finally:
            self._clip_done_seq = seq

    def _take_clipboard_text(self, txt: str) -> None:
        if not txt or not txt.strip().startswith(PAYLOAD_PREFIX):
            return
        meta = decode_payload_meta(txt)
        if not meta or not meta.get("findings"):
            return
        key = payload_key(meta, txt)
        # The same findings may have come over COM, also before others did
        if key == self._last_payload_key or self.window.payload_state(key)["status"] == "applied":
            return
        self._last_payload_key = key
        self._close_screening()
        self.window.position_and_show()
        self.window.apply_workstation_payload(txt, sync_ris=True, force=False)

    def _on_serial_payload_bg(self, port_name: str, raw_text: str) -> dict:
        """Waits for the real outcome, however slow RIS is: the window goes on with the findings anyway, so
        giving up here would tell the workstation something wrong. It knows already that they arrived."""
        box: dict = {"done": threading.Event(), "result": None}
        self._ui_bridge.payloadReceived.emit(port_name, raw_text, box)
        while not box["done"].wait(0.05):
            if self._closing:
                return {"status": "error", "risPid": "", "message": "右機程式正在結束"}
        return box["result"] or {"status": "error", "risPid": "", "message": "未知錯誤"}

    def _payload_state(self, payload_id: str) -> dict[str, str]:
        """On a COM reading thread: what has become of findings the workstation sent."""
        return self.window.payload_state(f"id:{payload_id}")

    def _handle_serial_payload_ui(self, port_name: str, raw_text: str, box: dict) -> None:
        try:
            if self._closing:
                box["result"] = {"status": "error", "risPid": "", "message": "右機程式正在結束"}
                return
            meta = decode_payload_meta(raw_text)
            if not meta or not meta.get("findings"):
                box["result"] = {"status": "error", "risPid": "", "message": "病灶格式無效"}
                return
            key = payload_key(meta, raw_text)
            if self.window.payload_state(key)["status"] == "applied":
                cur_pid = self.window._last_ris_pid or self.window._pid_field.text()
                box["result"] = {
                    "status": "applied",
                    "risPid": cur_pid,
                    "message": f"已透過序列線 ({port_name}) 套用",
                }
                return
            self._close_screening()
            self.window.position_and_show()
            applied = self.window.apply_workstation_payload(raw_text, sync_ris=True, force=False)
            cur_pid = self.window._last_ris_pid or self.window._pid_field.text()
            if applied:
                self._last_payload_key = key
                box["result"] = {
                    "status": "applied",
                    "risPid": cur_pid,
                    "message": f"已透過序列線 ({port_name}) 套用",
                }
            elif self.window._pending_payload is not None:
                box["result"] = {
                    "status": "mismatch",
                    "risPid": cur_pid,
                    "message": f"右機 RIS 病歷號不符（RIS: {cur_pid or '空白'}）",
                }
            else:
                box["result"] = {"status": "error", "risPid": cur_pid, "message": "套用病灶失敗"}
        finally:
            box["done"].set()

    def _serial_status_popup(self) -> None:
        if not self.config.get("serial_enabled", True):
            self._QMessageBox.information(self.window, APP_TITLE, "目前設定為停用 USB 序列線接收。")
            return
        ports, stats = self._serial_mgr.active_ports(), self._serial_mgr.stats()
        lines = [left_pc.describe_left(self._serial_mgr.peers())]
        if ports:
            lines.append(f"右機已開啟的序列埠：{', '.join(ports)}（已開啟不代表左機在線）")
            lines += [f"{port}：{stats[port].summary()}" for port in ports if port in stats]
        else:
            lines.append("目前未偵測到可用序列埠（僅監聽剪貼簿）")
        msg = "\n".join(lines)
        self._QMessageBox.information(self.window, APP_TITLE, msg)

    def _ris_bridge_install_loop(self) -> None:
        while not self._closing:
            try:
                res = install_ris_agent()
            except Exception as exc:
                res = f"error:{exc}"
            self._ris_bridge_status = res
            if res != "pending_ris_running":
                return
            for _ in range(180):
                if self._closing:
                    return
                time.sleep(1.0)

    def _test_ris_popup(self) -> None:
        demo = mammo_ris_inject.read_ris_patient_demographics()
        if demo.get("ok"):
            msg = (
                f"RIS Java 橋接連線正常（Agent v{demo.get('agentVersion')}）\n\n"
                f"病歷號：{demo.get('patientId') or '(空白)'}\n"
                f"檢查單號：{demo.get('accessionNo') or '(空白)'}\n"
                f"醫囑名稱：{demo.get('orderName') or '未取得，將略過 ODT'}\n"
                f"姓名：{demo.get('patientName') or '(空白)'}\n"
                f"完整欄位支援：{'是' if demo.get('demographicsComplete') else '否（請重開 RIS 升級至 v7）'}"
            )
            self._QMessageBox.information(self.window, APP_TITLE, msg)
        else:
            self._QMessageBox.warning(self.window, APP_TITLE, str(demo.get("message") or demo.get("error")))

    def _repair_java_popup(self) -> None:
        if ris_bridge_setup.ris_private_jre_enabled(_settings_dir()):
            summary = install_ris_agent()
            self._ris_bridge_status = summary
            msg_map = {
                "ok": "私人 JRE 的 RIS 橋接已安裝／更新（免系統管理員）。請用桌面「…（Mammo Soon）」捷徑開啟 RIS。",
                "already": "私人 JRE 的 RIS 橋接已是最新版本。",
                "no_jre": "本機未偵測到 Java 1.4.2_19，無法建立私人 JRE。",
                "pending_ris_running": "私人 RIS 目前開啟中，請先關閉再試一次。",
                "no_bundle": "找不到內建的 RisBridgeAgent.jar。",
            }
            self._QMessageBox.information(self.window, APP_TITLE, msg_map.get(summary, f"安裝結果：{summary}"))
            return
        summary = ris_bridge_setup.summarize(ris_bridge_setup.install_all())
        if summary == "need_admin" and getattr(sys, "frozen", False):
            if ris_bridge_setup.run_elevated(sys.executable, "--install-ris-bridge"):
                summary = "ok"
        self._ris_bridge_status = summary
        msg_map = {
            "ok": "Java 1.4.2 RIS 橋接已安裝／更新，請重新啟動一次 RIS 報告系統。",
            "already": "Java 1.4.2 RIS 橋接已是最新版本。",
            "no_jre": "本機未偵測到 Java 1.4.2 JRE（例如 j2re1.4.2_19）。",
            "pending_ris_running": "RIS 目前開啟中，無法覆寫 JAR；請先關閉 RIS 再試一次。",
            "need_admin": "需要系統管理員權限才能寫入 Program Files (x86)\\Java。",
            "no_bundle": "找不到內建的 RisBridgeAgent.jar。",
        }
        self._QMessageBox.information(self.window, APP_TITLE, msg_map.get(summary, f"安裝結果：{summary}"))

    def _create_ris_launchers(self) -> None:
        if not getattr(sys, "frozen", False):
            self._QMessageBox.information(self.window, APP_TITLE, "請由安裝後的 MammoSoonRight.exe 建立捷徑。")
            return
        made, reason = ris_private_jre.create_detected_launchers(sys.executable, _settings_dir())
        old = [p for p in ris_private_jre.read_launchers(_settings_dir()) if p not in made]
        ris_private_jre.write_launchers(_settings_dir(), old + made)
        if made:
            names = "、".join(os.path.splitext(os.path.basename(p))[0] for p in made)
            msg = f"已在桌面建立：{names}\n請用這個捷徑開啟 RIS，不要同時開原捷徑。"
        else:
            msg = "未建立 RIS 捷徑。" + reason
        self._QMessageBox.information(self.window, APP_TITLE, msg)

    def quit(self) -> None:
        """Call off the last search first, while messages can still be shown and COM is open. A RIS
        temp-save under way gets the time for its receipt. The event loop goes on meanwhile; the
        windows are already gone."""
        if self._quitting:
            return
        self._closing = self._quitting = True
        self._image_service.stop()
        self._clip_timer.stop()
        self._ris_timer.stop()
        self._left_timer.stop()
        if self._left_box is not None:
            self._left_box.close()
        self._stop_handoff()
        self._benign_key.set_enabled(False)
        self._close_screening()
        self._close_image_box()
        self.window.hide()
        menu = self.tray.contextMenu()
        if menu is not None:
            menu.setEnabled(False)
        self.tray.setToolTip(f"{APP_TITLE} 結束中…")
        self._quit_deadline = time.monotonic() + QUIT_WAIT_S
        self._stage_deadline = time.monotonic() + QUIT_STAGE_WAIT_S
        if not self._finish_quit():
            from PySide6.QtCore import QTimer

            self._quit_timer = QTimer(self.qt_app)
            self._quit_timer.timeout.connect(self._finish_quit)
            self._quit_timer.start(50)

    def _stop_handoff(self) -> None:
        if self._handoff_poller is not None:
            self._handoff_poller.stop()
        if self._handoff_board is not None:
            self._handoff_board.hide()
        if self._assistant_window is not None:
            self._assistant_window.shut_down()

    def _staged(self, timeout_s: float = 0.0) -> bool:
        """No temp-save in RIS is under way (any more)."""
        return self._assistant_window is None or self._assistant_window.wait_stage(timeout_s)

    @staticmethod
    def _open_ends(done: bool, staged: bool) -> str:
        return "\n".join(filter(None, ["" if done else QUIT_UNCONFIRMED, "" if staged else QUIT_STAGE_UNCONFIRMED]))

    def _finish_quit(self) -> bool:
        """End the program once the image service and a RIS temp-save are done or have taken too long.
        False: not yet."""
        if self._ended:
            return True
        done = self._image_service.finished
        if not done and time.monotonic() < self._quit_deadline:
            return False
        staged = self._staged()
        if not staged and time.monotonic() < self._stage_deadline:
            return False
        if self._quit_timer is not None:
            self._quit_timer.stop()  # first: the warning below runs the event loop
        unconfirmed = self._open_ends(done, staged)
        while True:
            count = len(self._image_service.warnings)
            warning = self._last_image_warning(count, unconfirmed)
            if not warning:
                break
            record_unconfirmed_cancel(warning)  # first: Windows may end the program meanwhile
            self._warn_before_quit(warning)
            self._image_service.acknowledge(count)
            unconfirmed = ""  # said; the service may have come to an end and given another one meanwhile
        self._ended = True
        self._stop_serial()
        self.tray.hide()
        self.qt_app.quit()
        return True

    def _last_image_warning(self, count: int, unconfirmed: str) -> str:
        """The first `count` warnings nobody has acknowledged yet, also from before quitting."""
        known = describe_image_warnings(self._image_service.warnings[:count])
        return "\n".join(filter(None, [known, unconfirmed]))

    def _warn_before_quit(self, text: str) -> None:
        """Waits until it has been read: a tray notification would vanish together with the tray icon."""
        from PySide6.QtCore import Qt

        box = self._QMessageBox(self._QMessageBox.Icon.Warning, APP_TITLE, text)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.exec()

    def _stop_serial(self) -> None:
        try:
            self._serial_mgr.stop()
        except Exception:
            pass

    def run(self) -> int:
        code = int(self.qt_app.exec())
        self._stop_background()
        return code

    def _stop_background(self) -> None:
        """The event loop ended before quit() came to its end or without it, for example because Windows
        is shutting down. Nothing can be shown any more, but the last search is still called off before
        COM is closed, and what nobody has acknowledged is written down."""
        if self._ended:
            return
        self._ended = True
        self._closing = True
        if self._quit_timer is not None:
            self._quit_timer.stop()
        self._image_service.stop()
        self._stop_handoff()
        done = self._image_service.wait_stopped(5.0)
        warning = self._last_image_warning(len(self._image_service.warnings),
                                           self._open_ends(done, self._staged(5.0)))
        if warning:
            record_unconfirmed_cancel(warning)
        self._stop_serial()


def write_ris_row_attributes(out: Path) -> int:
    """Write the RIS row's attribute names and which one gave the order name. Never values."""
    res = mammo_ris_inject.read_row_attribute_names()
    if res["ok"]:
        lines = [f"醫囑名稱欄位：{res['orderNameAttr'] or '未找到'}",
                 f"可能的欄位：{'、'.join(res['candidates']) or '無'}", "", "畫面表格（標題／欄位／列數）："]
        lines += [f"「{t['caption'] or '無標題'}」 {'、'.join(t['columns']) or '無欄位'} （{t['rows']} 列）"
                  for t in res.get("tables") or []] or ["無"]
        lines += ["", "欄位名稱："] + (res["names"] or ["無"])
    else:
        lines = [f"讀取失敗：{res['error']}", "請先在 RIS 開啟一筆乳攝檢單，再執行一次。"]
    try:
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        return 1
    return 0 if res["ok"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--minimized", action="store_true", help="啟動時常駐系統匣不顯示主視窗")
    parser.add_argument("--install-ris-bridge", action="store_true", help="安裝／更新 Java RIS 外掛後結束")
    parser.add_argument("--launch-ris", default=None, metavar="LNK",
                        help="以私人 JRE 開啟原 RIS 捷徑指向的 RIS（免系統管理員）")
    parser.add_argument("--ris-jnlp", default=None, help="--launch-ris 限定的 JNLP 名稱，不符時停止")
    parser.add_argument("--self-test", action="store_true", help="執行離線自我測試後結束")
    parser.add_argument("--self-test-out", default=None, help="將自我測試輸出寫入指定檔案")
    parser.add_argument("--prior-sync", action="store_true", help="僅開啟舊片同步")
    parser.add_argument("--assistant-handoff", action="store_true", help="開啟獨立助理備稿視窗")
    parser.add_argument("--ris-row-attributes", default=None, metavar="PATH",
                        help="將 RIS 目前檢單的欄位名稱（不含內容）寫入指定檔案後結束")
    args = parser.parse_args(argv)

    if args.ris_row_attributes:
        return write_ris_row_attributes(Path(args.ris_row_attributes))

    if args.prior_sync:
        from bridge import prior_window
        prior_window.main()
        return 0

    if args.assistant_handoff:
        from PySide6.QtWidgets import QApplication
        from app.ui_assistant_handoff import AssistantHandoffWindow

        if ris_bridge_setup.ris_private_jre_enabled(_settings_dir()):
            mammo_ris_inject.AGENT_PROCESS_GUARD = ris_private_jre.agent_process_problem
        qt_app = QApplication(sys.argv)
        win = AssistantHandoffWindow()
        win.show()
        return qt_app.exec()

    if args.launch_ris:
        return launch_private_ris(args.launch_ris, args.ris_jnlp)

    if args.install_ris_bridge:
        return 0 if install_ris_agent() in ("ok", "already", "no_jre") else 1

    if args.self_test:
        return run_self_test(args.self_test_out)

    mutex, already_exists = _acquire_single_instance()
    if already_exists:
        if not args.minimized:
            _signal_existing_instance()
        return 0

    ctrl = RightPcController(minimized=args.minimized)
    try:
        return ctrl.run()
    finally:
        if mutex is not None and sys.platform == "win32":
            ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(mutex))


if __name__ == "__main__":
    sys.exit(main())
