"""Main entry point for the Left Workstation Mammography Helper."""

from __future__ import annotations

import argparse
import ctypes
import queue
import sys
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from workstation import __version__
from workstation.com_answers import Entry, answer_screen, answer_status, read_chart_numbers
from workstation.config import load_config, save_config
from workstation.ocr_engine import (
    MonitorInfo,
    OcrEngine,
    analyze_image_2pass,
    get_monitors,
    set_dpi_aware,
)


def get_cursor_pos() -> tuple[int, int]:
    """Read physical cursor coordinates via Win32 GetCursorPos."""
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def run_selftest(out_path: str | None = None) -> int:
    """Run an offline end-to-end synthetic 1400x1750 4-up mammogram OCR verification."""
    lines: list[str] = [f"Mammo Soon v{__version__}"]
    try:
        set_dpi_aware()
        img = Image.new("RGB", (1400, 1750), (12, 12, 16))
        draw = ImageDraw.Draw(img)
        draw.line([(700, 0), (700, 1750)], fill=(90, 90, 90), width=3)
        draw.line([(0, 875), (1400, 875)], fill=(90, 90, 90), width=3)

        try:
            font_lg = ImageFont.truetype("arial.ttf", 36)
            font_md = ImageFont.truetype("arial.ttf", 28)
        except Exception:
            font_lg = ImageFont.load_default()
            font_md = ImageFont.load_default()

        draw.text((40, 35), "R-CC", fill=(245, 245, 245), font=font_lg)
        draw.text((200, 35), "PID: 0291880", fill=(220, 220, 220), font=font_md)
        draw.text((40, 80), "DOB: 1969-08-29", fill=(200, 200, 200), font=font_md)
        draw.text((280, 380), "12 mm(Act)", fill=(255, 255, 255), font=font_md)
        draw.text((40, 810), "52 mm  29 kVp  80 mAs", fill=(210, 210, 210), font=font_md)

        draw.text((40, 910), "R-MLO", fill=(245, 245, 245), font=font_lg)
        draw.text((220, 910), "Study: 2026/12/01", fill=(230, 230, 230), font=font_md)
        draw.text((310, 1300), "48 mm(Act)", fill=(255, 255, 255), font=font_md)

        draw.text((1220, 35), "L-CC", fill=(245, 245, 245), font=font_lg)
        draw.text((880, 35), "2024/11/10", fill=(210, 210, 210), font=font_md)
        draw.text((920, 420), "25 mm(Act)", fill=(255, 255, 255), font=font_md)

        draw.text((1200, 910), "L-MLO", fill=(245, 245, 245), font=font_lg)

        # Different zoom levels on the two rows must not introduce extra measurements.
        draw.text((504, 834), "17 mm (Act)", fill=(220, 220, 220), font=font_md)
        draw.text((300, 1450), "20 mm (ACT)", fill=(255, 255, 255), font=font_md)
        draw.text((290, 1680), "20 mm (ACT)", fill=(220, 220, 220), font=font_md)

        mon = MonitorInfo(index=1, left=0, top=0, width=1400, height=1750)
        cfg = load_config()
        engine = OcrEngine.get_instance()

        res_r = analyze_image_2pass(img, 330.0, 1320.0, mon, cfg, engine=engine)
        vals_r = [m.value_cm for m in res_r.measurements]
        lines.append(
            f"Cursor BL -> side={res_r.side} ({res_r.side_source}), meas={vals_r}, "
            f"study_date={res_r.study_date}, pids={res_r.pid_candidates}"
        )
        assert res_r.side == "Rt", f"Expected Rt, got {res_r.side}"
        assert "4.8" in vals_r, f"Expected 4.8 in {vals_r}"
        assert "1.2" in vals_r, f"Expected 1.2 (from 12 mm) in {vals_r}"
        assert "1.7" not in vals_r, f"Unexpected upper scale: {vals_r}"
        twenties = [m for m in res_r.measurements if m.value_cm == "2"]
        assert len(twenties) == 1 and abs(twenties[0].cy - 1465) < 40, f"Check 20 mm scale: {vals_r}"
        assert "5.2" not in vals_r, f"Technical thickness 5.2 should be excluded: {vals_r}"
        assert "2.5" not in vals_r, f"Contralateral L-CC 2.5 should be excluded: {vals_r}"
        assert res_r.study_date == "2026-12-01", f"Expected 2026-12-01, got {res_r.study_date}"
        assert "0291880" in res_r.pid_candidates, f"Expected 0291880 in {res_r.pid_candidates}"

        res_l = analyze_image_2pass(img, 950.0, 440.0, mon, cfg, engine=engine)
        vals_l = [m.value_cm for m in res_l.measurements]
        lines.append(f"Cursor TR -> side={res_l.side} ({res_l.side_source}), meas={vals_l}")
        assert res_l.side == "Lt", f"Expected Lt, got {res_l.side}"
        assert set(vals_l) == {"2.5"}, f"Expected only 2.5 in {vals_l}"

        lines.append(
            f"OCR backend: {engine.backend} ({res_r.elapsed_ms:.0f} ms / {res_l.elapsed_ms:.0f} ms)"
        )
        lines.append("SELFTEST PASSED")
        output = "\n".join(lines)
        print(output)
        if out_path:
            Path(out_path).write_text(output + "\n", encoding="utf-8")
        return 0
    except Exception as exc:
        lines.append(f"SELFTEST FAILED: {exc}")
        output = "\n".join(lines)
        print(output, file=sys.stderr)
        if out_path:
            Path(out_path).write_text(output + "\n", encoding="utf-8")
        return 1


def parse_hotkey_win32(hotkey_str: str) -> tuple[int, int] | None:
    """Parse a hotkey string like 'Ctrl+S' or 'F2' into (modifiers, vk_code) for Win32 RegisterHotKey."""
    if not hotkey_str or not isinstance(hotkey_str, str):
        return None
    parts = [p.strip().upper() for p in hotkey_str.split("+") if p.strip()]
    if not parts:
        return None

    mods = 0x4000  # MOD_NOREPEAT
    vk: int | None = None
    for part in parts:
        if part in ("CTRL", "CONTROL"):
            mods |= 0x0002
        elif part == "ALT":
            mods |= 0x0001
        elif part == "SHIFT":
            mods |= 0x0004
        elif part in ("WIN", "META", "SUPER"):
            mods |= 0x0008
        elif part.startswith("F") and part[1:].isdigit():
            f_num = int(part[1:])
            if 1 <= f_num <= 24:
                vk = 0x6F + f_num
            else:
                return None
        elif len(part) == 1 and ("A" <= part <= "Z" or "0" <= part <= "9"):
            vk = ord(part)
        else:
            return None

    if vk is None:
        return None
    return mods, vk


def _to_pynput_hotkey(hotkey_str: str) -> str:
    parts = [p.strip().lower() for p in hotkey_str.split("+") if p.strip()]
    mapped: list[str] = []
    for p in parts:
        if p in ("ctrl", "control"):
            mapped.append("<ctrl>")
        elif p == "alt":
            mapped.append("<alt>")
        elif p == "shift":
            mapped.append("<shift>")
        elif len(p) > 1:
            mapped.append(f"<{p}>")
        else:
            mapped.append(p)
    return "+".join(mapped)


def _create_tray_qicon():
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(QColor(18, 18, 20))
    p.setPen(QPen(QColor(255, 255, 255), 2.5))
    p.drawRoundedRect(QRectF(2, 2, 60, 60), 16, 16)

    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(255, 255, 255), 3.4))
    p.drawEllipse(QRectF(14, 17, 19, 30))
    p.setPen(QPen(QColor(168, 168, 174), 3.4))
    p.drawEllipse(QRectF(31, 17, 19, 30))
    p.end()
    return QIcon(pm)


class WorkstationApp:
    """Tray-resident workstation controller bridging pynput to PySide6 Qt 6."""

    def __init__(self) -> None:
        from PySide6.QtCore import Qt, QTimer
        from PySide6.QtGui import QAction, QGuiApplication
        from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

        set_dpi_aware()
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )

        self.qt_app = QApplication(sys.argv)
        self.qt_app.setStyle("Fusion")
        self.qt_app.setQuitOnLastWindowClosed(False)

        self.config = load_config()
        self.events: queue.Queue[str] = queue.Queue()

        from workstation.auto_retrieval import AutoRetrieval
        from workstation.com_menu import ComMenu
        from workstation.search_order_store import SearchOrderStore
        from workstation.search_receiver import SearchReceiver
        from workstation.serial_link import WorkstationComLink
        from workstation.ui_popup import PopupWindow

        # The only user of the COM port in this process: reports, searches and the settings test
        self.com_link = WorkstationComLink()
        self.popup = PopupWindow(
            config_getter=lambda: self.config,
            on_open_settings=lambda: self.events.put("settings"),
            on_config_changed=self._on_config_saved,
            serial_sender=self.com_link,
            notify=lambda text, warning: self._show_notification(text, warning, "傳送病灶"),
        )
        self._calibrate_dlg = None
        self._key_listener = None
        self._mouse_listener = None

        self._tray = QSystemTrayIcon(_create_tray_qicon(), self.qt_app)
        self._tray.setToolTip(f"乳攝結構化小工具 v{__version__} ({self.config.get('hotkey', 'Ctrl+S')})")
        menu = QMenu()
        act_version = QAction(f"Mammo Soon v{__version__}", menu)
        act_version.setEnabled(False)
        menu.addAction(act_version)
        menu.addSeparator()
        act_open = QAction("立即開啟輸入視窗", menu)
        act_open.triggered.connect(lambda: self.events.put("trigger"))
        act_settings = QAction("設定與 5MP OCR 測試", menu)
        act_settings.triggered.connect(lambda: self.events.put("settings"))
        act_quit = QAction("結束程式", menu)
        act_quit.triggered.connect(lambda: self.events.put("quit"))
        menu.addAction(act_open)
        menu.addAction(act_settings)
        self.auto_retrieval = AutoRetrieval(
            config=lambda: self.config,
            save=self._save_config_keys,
            link=self.com_link,
            busy=lambda: self.popup.in_use,
            unsent=lambda: self.popup.has_staged_findings,
            settings_open=lambda: self._calibrate_dlg is not None,
            notify=self._show_notification,
            receiver=lambda run, notify: SearchReceiver(run, notify, order=SearchOrderStore()),
            parent=self.qt_app,
        )
        menu.addMenu(self.auto_retrieval.menu)
        self.com_menu = ComMenu(
            self.com_link, self._uses_com,
            lambda text, warning: self._show_notification(text, warning, "左右機連線"), parent=self.qt_app,
        )
        menu.addMenu(self.com_menu.menu)
        self._entry = Entry()
        self.com_link.answer("status", answer_status(lambda: self._entry))
        self.com_link.answer("screen", answer_screen(
            lambda: read_chart_numbers(dict(self.config)),
            lambda: self._entry.open or self.auto_retrieval.receiver.searching,
        ))
        menu.addSeparator()
        menu.addAction(act_quit)
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

        self._bind_listeners()
        threading.Thread(target=self._prewarm_ocr, daemon=True).start()

        self._poll_timer = QTimer(self.qt_app)
        self._poll_timer.timeout.connect(self._poll_events)
        self._poll_timer.start(30)
        self.auto_retrieval.restore()
        self._connect()

    def _uses_com(self) -> bool:
        return str(self.config.get("transport")) != "clipboard"

    def _connect(self) -> None:
        """Stay connected as long as the program runs. That does not take any searches: only the tray menu
        switches receiving on."""
        self.com_link.keep_connected(str(self.config.get("serial_port") or "auto") if self._uses_com() else None)

    def _open_right_report(self) -> None:
        """Asks the right PC to open its BI-RADS window. It writes nothing by itself."""

        def work() -> None:
            answer = self.com_link.ask("window", 1.0)
            if answer is None or answer.get("status") != "ok":
                self.events.put("no_right_report")

        threading.Thread(target=work, daemon=True, name="MammoRightReport").start()

    def _on_tray_activated(self, reason) -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.events.put("settings")

    def _prewarm_ocr(self) -> None:
        """Load the OCR models and run one throwaway pass so the first hotkey is not slow.

        The first inference at a new input size pays a one-off warm-up (~0.1 s OpenVINO,
        ~1 s ONNX Runtime), so warm up on an image the size of the largest monitor with a
        few text lines to exercise detection, recognition and the no-ruler local retry.
        """
        try:
            engine = OcrEngine.get_instance()
            mon = max(get_monitors(), key=lambda m: m.width * m.height)
            img = Image.new("RGB", (mon.width, mon.height), (8, 8, 10))
            draw = ImageDraw.Draw(img)
            try:
                font = ImageFont.truetype("arial.ttf", 20)
            except Exception:
                font = ImageFont.load_default()
            draw.text((30, 30), "R-CC  PID: 0000000", fill=(230, 230, 230), font=font)
            draw.text((30, 60), "Study: 2026/01/01", fill=(230, 230, 230), font=font)
            analyze_image_2pass(
                img, mon.width / 2.0, mon.height / 2.0, mon, dict(self.config), engine=engine
            )
        except Exception:
            pass

    def _bind_listeners(self) -> None:
        from pynput import keyboard, mouse

        if self._key_listener is not None:
            try:
                self._key_listener.stop()
            except Exception:
                pass
            self._key_listener = None

        if self._mouse_listener is not None:
            try:
                self._mouse_listener.stop()
            except Exception:
                pass
            self._mouse_listener = None

        hk = _to_pynput_hotkey(self.config.get("hotkey", "Ctrl+S"))
        keys = {hk: lambda: self.events.put("trigger")}
        report_key = str(self.config.get("report_hotkey") or "")
        if report_key and _to_pynput_hotkey(report_key) != hk:
            keys[_to_pynput_hotkey(report_key)] = lambda: self.events.put("right_report")
        try:
            self._key_listener = keyboard.GlobalHotKeys(keys)
            self._key_listener.daemon = True
            self._key_listener.start()
        except Exception:
            pass

        mb_mode = self.config.get("mouse_button", "none")
        if mb_mode in ("x1", "x2"):
            target_btn = mouse.Button.x1 if mb_mode == "x1" else mouse.Button.x2

            def on_click(_x: int, _y: int, button: Any, pressed: bool) -> None:
                if pressed and button == target_btn:
                    self.events.put("trigger")

            try:
                self._mouse_listener = mouse.Listener(on_click=on_click)
                self._mouse_listener.daemon = True
                self._mouse_listener.start()
            except Exception:
                pass

    def _poll_events(self) -> None:
        self._entry = self.popup.entry
        try:
            while True:
                ev = self.events.get_nowait()
                if ev == "trigger":
                    mx, my = get_cursor_pos()
                    self.popup.trigger_at_cursor(mx, my)
                elif ev == "settings":
                    self._open_settings()
                elif ev == "right_report":
                    self._open_right_report()
                elif ev == "no_right_report":
                    self._show_notification(
                        "右機沒有開啟報告視窗：序列線未連線，或右機程式沒有回應。", True, "左右機連線"
                    )
                elif ev == "quit":
                    self._shutdown()
                    return
        except queue.Empty:
            pass

    def _open_settings(self) -> None:
        from workstation.ui_calibrate import CalibrateDialog

        if self._calibrate_dlg is not None:
            try:
                if self._calibrate_dlg.isVisible():
                    self._calibrate_dlg.raise_()
                    self._calibrate_dlg.activateWindow()
                    return
            except RuntimeError:
                self._calibrate_dlg = None

        dlg = CalibrateDialog(
            None,
            self.config,
            get_cursor_pos=get_cursor_pos,
            on_saved=self._on_config_saved,
            serial_sender=self.com_link,
        )
        dlg.destroyed.connect(lambda: setattr(self, "_calibrate_dlg", None))
        self._calibrate_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _show_notification(self, text: str, warning: bool, title: str = "PACS 自動換病例號") -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        icon = QSystemTrayIcon.MessageIcon.Warning if warning else QSystemTrayIcon.MessageIcon.Information
        self._tray.showMessage(title, text, icon, 4000)

    def _save_config_keys(self, changes: dict[str, Any]) -> bool:
        self.config = {**self.config, **changes}
        try:
            save_config(self.config)
        except OSError:
            self._show_notification("設定無法存檔，重新啟動後請再確認自動換片設定。", True)
            return False
        return True

    def _on_config_saved(self, new_cfg: dict[str, Any]) -> None:
        from workstation.auto_retrieval import CONFIG_KEYS

        # The settings window and the popup save a copy that may predate the last tray menu change
        current = {key: self.config[key] for key in CONFIG_KEYS if key in self.config}
        self.config = dict(new_cfg)
        if any(self.config.get(key) != value for key, value in current.items()):
            self._save_config_keys(current)
        self.auto_retrieval.config_changed()
        self._connect()
        self._bind_listeners()
        self.popup.apply_config(self.config)
        self._tray.setToolTip(f"乳攝結構化小工具 v{__version__} ({self.config.get('hotkey', 'Ctrl+S')})")

    def _shutdown(self) -> None:
        self._poll_timer.stop()
        self.com_menu.stop()
        self.auto_retrieval.shutdown()
        for listener in (self._key_listener, self._mouse_listener):
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    pass
        self._tray.hide()
        self.qt_app.quit()

    def run(self) -> int:
        return int(self.qt_app.exec())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mammo Workstation Helper")
    parser.add_argument("--selftest", action="store_true", help="Run offline OCR self-test")
    parser.add_argument("--selftest-out", type=str, default=None, help="Optional file to write selftest output")
    args = parser.parse_args(argv)

    if args.selftest:
        return run_selftest(args.selftest_out)

    app = WorkstationApp()
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
