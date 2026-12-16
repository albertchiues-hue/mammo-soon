"""Unit & integration tests for serial-first transport with automatic clipboard fallback."""

from __future__ import annotations

import os
from pathlib import Path
import queue
import sys
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import app.config as rp_config
from app.stats_store import StatsStore
from app.ui_main_window import RightPcMainWindow, SettingsDialog
from workstation.config import load_config
from workstation.ocr_engine import CaptureResult
from workstation.schema import decode_payload_meta, encode_payload
from workstation.serial_link import (
    SerialReceiverManager,
    SerialSender,
    list_serial_ports,
    normalize_port_setting,
)
from workstation.ui_calibrate import CalibrateDialog
from workstation.ui_popup import PopupWindow


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setStyle("Fusion")
    return app


class _WireEnd:
    def __init__(self, rx_q: queue.Queue, tx_q: queue.Queue) -> None:
        self.rx_q = rx_q
        self.tx_q = tx_q
        self.open_lock = threading.Lock()
        self.opened = False
        self.disconnected = False


class MockSerialBus:
    """In-memory paired COM cables + silent/broken ports for deterministic tests."""

    def __init__(self) -> None:
        self.pairs: dict[tuple[str, str], tuple[_WireEnd, _WireEnd]] = {}
        self.silent_ports: set[str] = set()
        self._ends_by_side_port: dict[tuple[str, str], _WireEnd] = {}
        self.open_counts: dict[str, int] = {}

    def connect(self, left_port: str, right_port: str) -> None:
        q_lr: queue.Queue = queue.Queue()
        q_rl: queue.Queue = queue.Queue()
        left_end = _WireEnd(rx_q=q_rl, tx_q=q_lr)
        right_end = _WireEnd(rx_q=q_lr, tx_q=q_rl)
        self.pairs[(left_port, right_port)] = (left_end, right_end)
        self._ends_by_side_port[("left", left_port)] = left_end
        self._ends_by_side_port[("right", right_port)] = right_end

    def unplug(self, left_port: str, right_port: str) -> None:
        pair = self.pairs.pop((left_port, right_port), None)
        if pair:
            pair[0].disconnected = True
            pair[1].disconnected = True
        self._ends_by_side_port.pop(("left", left_port), None)
        self._ends_by_side_port.pop(("right", right_port), None)

    def listed_ports(self, side: str) -> list[str]:
        active = [p for (s, p) in self._ends_by_side_port if s == side]
        return sorted(set(active) | self.silent_ports, key=lambda s: int(s[3:]))

    def make_factory(self, side: str):
        bus = self

        class _MockPort:
            def __init__(self, port: str, baudrate: int = 115200) -> None:
                self.port = port
                self.baudrate = baudrate
                bus.open_counts[f"{side}:{port}"] = bus.open_counts.get(f"{side}:{port}", 0) + 1
                if port in bus.silent_ports and ("left", port) not in bus._ends_by_side_port:
                    self._end = _WireEnd(queue.Queue(), queue.Queue())
                else:
                    end = bus._ends_by_side_port.get((side, port))
                    if end is None or end.disconnected:
                        raise OSError(f"Port {port} not available")
                    self._end = end
                if not self._end.open_lock.acquire(blocking=False):
                    raise OSError(f"Port {port} already open")
                self._end.opened = True
                self._closed = False

            def purge(self) -> None:
                while not self._end.rx_q.empty():
                    try:
                        self._end.rx_q.get_nowait()
                    except queue.Empty:
                        break

            def write_line(self, text: str) -> None:
                if self._closed or self._end.disconnected:
                    raise OSError("Port disconnected")
                self._end.tx_q.put(text.rstrip("\r\n"))

            def read_line(self, timeout_s: float = 0.25) -> str | None:
                deadline = time.monotonic() + timeout_s
                while True:
                    if self._closed or self._end.disconnected:
                        raise OSError("Port disconnected")
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return None
                    try:
                        return self._end.rx_q.get(timeout=min(0.03, rem))
                    except queue.Empty:
                        continue

            def close(self) -> None:
                if not self._closed:
                    self._closed = True
                    self._end.opened = False
                    try:
                        self._end.open_lock.release()
                    except RuntimeError:
                        pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                self.close()

        return _MockPort


def test_normalize_port_and_registry_listing() -> None:
    assert normalize_port_setting("") == "auto"
    assert normalize_port_setting("AUTO") == "auto"
    assert normalize_port_setting("com04") == "COM4"
    assert isinstance(list_serial_ports(), list)


def test_serial_auto_discovery_caching_and_hotplug_reconnect() -> None:
    bus = MockSerialBus()
    bus.silent_ports.add("COM1")
    bus.connect("COM5", "COM6")

    received: list[tuple[str, str]] = []

    def on_payload(port: str, raw: str) -> dict:
        received.append((port, raw))
        return {"status": "applied", "risPid": "0291880", "message": f"OK via {port}"}

    mgr = SerialReceiverManager(
        on_payload,
        port_setting="auto",
        port_factory=bus.make_factory("right"),
        port_lister=lambda: bus.listed_ports("right"),
        scan_interval_s=0.05,
    )
    sender = SerialSender(
        port_factory=bus.make_factory("left"),
        port_lister=lambda: bus.listed_ports("left"),
        ping_timeout_s=0.08,
        ack_timeout_s=0.4,
    )

    mgr.start()
    try:
        # Wait until right receiver opens COM6
        for _ in range(30):
            if "COM6" in mgr.active_ports():
                break
            time.sleep(0.02)
        assert "COM6" in mgr.active_ports()

        payload1 = encode_payload(
            [{"type": "mass", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "4.5", "size": "1.2", "shape": "oval", "margin": "spiculated", "density": "high density"}],
            study_date="2026-12-15",
            pid_candidates=["0291880"],
        )
        res1 = sender.send_payload(payload1, port_setting="auto")
        assert res1.ok and res1.status == "applied" and res1.port == "COM5"
        assert len(received) == 1 and received[0][0] == "COM6"

        # Second send reuses cached COM5 without probing silent COM1 again
        com1_before = bus.open_counts.get("left:COM1", 0)
        res2 = sender.send_payload(payload1, port_setting="auto")
        assert res2.ok and res2.port == "COM5"
        assert bus.open_counts.get("left:COM1", 0) == com1_before

        # Unplug COM5<->COM6 and plug in COM7<->COM8; sender & receiver recover automatically
        bus.unplug("COM5", "COM6")
        time.sleep(0.08)
        bus.connect("COM7", "COM8")
        for _ in range(30):
            if "COM8" in mgr.active_ports():
                break
            time.sleep(0.02)
        res3 = sender.send_payload(payload1, port_setting="auto")
        assert res3.ok and res3.port == "COM7"
        assert received[-1][0] == "COM8"
    finally:
        mgr.stop()


def test_popup_serial_first_fallback_and_mismatch_behavior(monkeypatch, tmp_path: Path) -> None:
    app = _get_qapp()
    copied: list[str] = []
    monkeypatch.setattr("workstation.ui_popup.set_clipboard_text", copied.append)

    bus = MockSerialBus()
    bus.connect("COM4", "COM9")
    rx_mode = {"status": "applied", "risPid": "0291880"}

    def on_payload(_port: str, _raw: str) -> dict:
        return dict(rx_mode)

    mgr = SerialReceiverManager(
        on_payload,
        port_setting="COM9",
        port_factory=bus.make_factory("right"),
        port_lister=lambda: bus.listed_ports("right"),
        scan_interval_s=0.05,
    )
    sender = SerialSender(
        port_factory=bus.make_factory("left"),
        port_lister=lambda: bus.listed_ports("left"),
        ping_timeout_s=0.08,
        ack_timeout_s=0.4,
    )

    cfg = load_config(tmp_path / "missing.json")
    assert cfg["transport"] == "serial_then_clipboard"
    popup = PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None, serial_sender=sender)
    mgr.start()

    try:
        for _ in range(30):
            if "COM9" in mgr.active_ports():
                break
            time.sleep(0.02)

        popup._apply_capture_result(0, CaptureResult(side="Rt", side_source="R-CC", pid_candidates=["0291880"]))

        def _stage_mass() -> None:
            popup._groups["side"].set("Rt")
            popup._groups["quadrant"].set(["UOQ"])
            popup._groups["depth"].set("middle third")
            popup._dist_field.setText("4.5")
            popup._size_field.setText("1.2")
            popup._groups["shape"].set("oval")
            popup._groups["margin"].set("spiculated")
            popup._groups["density"].set("high density")

        # 1) Connected serial -> sends via COM4, clipboard untouched
        _stage_mass()
        popup._send_to_clipboard()
        assert copied == []
        assert "COM4" in popup._status_lbl.text()

        # 2) Right PC reports patient mismatch -> intercepts, preserves queue, does NOT fall back to clipboard
        rx_mode.update({"status": "mismatch", "risPid": "9999999", "message": "右機 RIS 病歷號不符（RIS: 9999999）"})
        _stage_mass()
        popup._add_to_queue()
        assert len(popup._queue) == 1
        popup._send_to_clipboard()
        assert copied == []
        assert len(popup._queue) == 1
        assert not popup._error_banner.isHidden()

        # 3) Unplug serial cable in default 'serial_then_clipboard' -> auto-falls back to clipboard
        bus.unplug("COM4", "COM9")
        popup._send_to_clipboard()
        assert len(copied) == 1
        assert decode_payload_meta(copied[-1]) is not None
        assert len(popup._queue) == 0

        # 4) Serial-only mode when unplugged -> errors, no clipboard write
        cfg["transport"] = "serial"
        _stage_mass()
        popup._add_to_queue()
        popup._send_to_clipboard()
        assert len(copied) == 1
        assert len(popup._queue) == 1

        # 5) Clipboard-only mode -> writes clipboard immediately without probing serial
        cfg["transport"] = "clipboard"
        bus.connect("COM4", "COM9")
        popup._send_to_clipboard()
        assert len(copied) == 2
        assert len(popup._queue) == 0
    finally:
        mgr.stop()
        popup.close()
        app.processEvents()


def test_dialogs_persist_serial_settings_and_right_pc_ui_integration(tmp_path: Path) -> None:
    app = _get_qapp()

    # CalibrateDialog (Left PC)
    ws_cfg = load_config(tmp_path / "ws.json")
    cal = CalibrateDialog(
        None,
        ws_cfg,
        get_cursor_pos=lambda: (100, 100),
        on_saved=lambda _c: None,
    )
    t_idx = cal._transport_cb.findData("serial")
    cal._transport_cb.setCurrentIndex(t_idx)
    cal._serial_port_cb.setCurrentText("COM7")
    collected = cal._collect_config()
    assert collected["transport"] == "serial"
    assert collected["serial_port"] == "COM7"
    cal.close()

    # SettingsDialog (Right PC)
    rp_cfg = dict(rp_config.DEFAULT_CONFIG)
    assert rp_cfg["serial_enabled"] is True
    assert rp_cfg["serial_port"] == "auto"
    dlg = SettingsDialog(rp_cfg)
    dlg._serial_chk.setChecked(False)
    dlg._serial_port_combo.setCurrentText("com8")
    out_cfg = dlg.result_config()
    assert out_cfg["serial_enabled"] is False
    assert out_cfg["serial_port"] == "COM8"
    dlg.close()

    # End-to-end RightPcMainWindow integration via SerialReceiverManager
    store = StatsStore(tmp_path / "stats.db")
    ris_state = {"ok": True, "patientId": "0291880", "accessionNo": "HX1", "demographicsComplete": True}
    win = RightPcMainWindow(
        config_getter=lambda: rp_cfg,
        stats_store=store,
        ris_demographics_reader=lambda: dict(ris_state),
    )
    try:
        good_payload = encode_payload(
            [{"type": "arch", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "3.0"}],
            study_date="2026-12-15",
            pid_candidates=["0291880"],
        )
        assert win.apply_workstation_payload(good_payload, sync_ris=True) is True
        assert len(win.all_finding_cards()) == 1
    finally:
        win.close()
        app.processEvents()
