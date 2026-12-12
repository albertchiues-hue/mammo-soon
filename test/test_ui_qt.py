"""PySide6 Rad Soon UI, high-DPI zero-clipping, and contract tests."""

from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "windows")

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from workstation.config import load_config
from workstation.ocr_engine import CaptureResult, MeasurementCandidate
from workstation.schema import decode_payload_meta
from workstation.ui_calibrate import CalibrateDialog
from workstation.ui_popup import PopupWindow
from workstation.ui_theme import (
    DARK_THEME,
    LIGHT_THEME,
    MonitorMetrics,
    compute_clamped_bounds,
    compute_qt_clamped_geometry,
)

ROOT = Path(__file__).resolve().parents[1]


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setStyle("Fusion")
    return app


def test_clamped_geometry_dpi_and_monitor_matrix() -> None:
    cases = [
        (0, 0, 1920, 1040, 96, 1.0, 1880, 1000, "cursor"),
        (0, 0, 1920, 1040, 120, 1.25, 960, 520, "cursor"),
        (0, 0, 1920, 1040, 144, 1.5, 1900, 1020, "cursor"),
        (0, 0, 1920, 1040, 192, 2.0, 100, 100, "cursor"),
        (0, 0, 1366, 728, 120, 1.25, 1300, 700, "cursor"),
        (-2048, 0, 2048, 2520, 96, 1.0, -100, 2480, "cursor"),
        (0, 0, 1366, 728, 144, 1.5, 600, 350, "center"),
    ]
    for wl, wt, ww, wh, dpi, scale, mx, my, anchor in cases:
        metrics = MonitorMetrics(
            index=1,
            left=wl,
            top=wt,
            width=ww,
            height=wh + 40,
            work_left=wl,
            work_top=wt,
            work_w=ww,
            work_h=wh,
            dpi=dpi,
            scale=scale,
        )
        for dw, dh in ((560, 640), (920, 740), (560, 1000)):
            x, y, w, h = compute_clamped_bounds(mx, my, dw, dh, metrics, anchor_mode=anchor)
            assert w > 0 and h > 0
            assert w <= ww
            assert h <= wh
            assert x >= wl and y >= wt
            assert x + w <= wl + ww and y + h <= wt + wh

        qx, qy, qw, qh = compute_qt_clamped_geometry(
            mx, my, wl, wt, ww, wh, 560, 820, anchor_mode=anchor
        )
        assert qw <= ww and qh <= wh
        assert qx >= wl and qy >= wt
        assert qx + qw <= wl + ww and qy + qh <= wt + wh


def _is_achromatic(hex_color: str) -> bool:
    c = hex_color.strip().lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return max(r, g, b) - min(r, g, b) <= 4


def test_rad_soon_tokens_and_no_emojis() -> None:
    for theme in (DARK_THEME, LIGHT_THEME):
        for key, val in theme.items():
            if key == "name":
                continue
            assert val.startswith("#") and len(val) == 7, f"Invalid hex {key}={val}"
            assert _is_achromatic(val), f"Non-grayscale token {key}={val} in {theme['name']}"

    assert DARK_THEME["surface_base"] == "#0F0F0F"
    assert DARK_THEME["surface_inverse"] == "#F5F5F5"
    assert LIGHT_THEME["surface_base"] == "#FFFFFF"
    assert LIGHT_THEME["surface_inverse"] == "#121212"

    content_js = (ROOT / "right-pc" / "chrome-extension" / "content.js").read_text(encoding="utf-8")
    for preserved_id in (
        "mammo-helper-dock",
        "mammo-helper-toast",
        "mh-confirm-box",
        "mh-confirm-text",
        "mh-confirm-apply",
        "mh-confirm-skip",
        "mh-status-badge",
        "mh-read-now",
        "mh-toggle-manual",
        "mh-auto-check",
        "mh-date-check",
        "mh-replace-check",
        "mh-manual-box",
        "mh-manual-input",
    ):
        assert preserved_id in content_js, f"Missing preserved DOM id: {preserved_id}"

    banned_chars = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    for path in (
        ROOT / "workstation" / "ui_theme.py",
        ROOT / "workstation" / "ui_widgets.py",
        ROOT / "workstation" / "ui_popup.py",
        ROOT / "workstation" / "ui_calibrate.py",
        ROOT / "workstation" / "ui_snip.py",
        ROOT / "right-pc" / "chrome-extension" / "content.js",
    ):
        txt = path.read_text(encoding="utf-8")
        assert not banned_chars.search(txt), f"Unexpected emoji/symbol glyph in {path.name}"


def test_qt_popup_zero_clipping_and_contracts(monkeypatch, tmp_path) -> None:
    app = _get_qapp()
    captured: list[str] = []
    monkeypatch.setattr("workstation.ui_popup.set_clipboard_text", lambda s: captured.append(s))

    cfg = load_config(tmp_path / "missing.json")
    popup = PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None)

    sample_res = CaptureResult(
        side="Rt",
        side_source="OCR(視野): R-CC",
        measurements=[
            MeasurementCandidate(
                value_cm=f"{i + 1}.2",
                raw_text=f"{(i + 1) * 12} mm(Act)",
                unit="mm",
                raw_value=float((i + 1) * 12),
                cx=100.0,
                cy=100.0,
                dist_to_cursor=20.0,
                scope="viewport" if i == 0 else "same_side",
                is_act=True,
            )
            for i in range(6)
        ],
        study_date="2026-12-01",
        pid_candidates=["0291880"],
    )
    popup._capture_seq = 1
    popup._apply_capture_result(1, sample_res)

    try:
        # Test constrained and scaled work areas (including 1920x1080 @ 200% -> 960x520 logical)
        work_areas = [
            (QRect(0, 0, 1920, 1040), 1.0, "dark", "auto"),
            (QRect(0, 0, 1366, 728), 1.25, "light", "auto"),
            (QRect(0, 0, 960, 520), 2.0, "dark", "auto"),
            (QRect(0, 0, 1280, 760), 1.0, "light", "125%"),
        ]
        for avail, dpr, theme, scale in work_areas:
            cfg["theme"] = theme
            cfg["ui_scale"] = scale
            popup._apply_theme_and_scale(theme, 1.0)
            for ftype in ("mass", "calc", "asym", "arch"):
                popup.switch_tab(ftype, relayout=False)
                popup._set_error("測試驗證訊息：請補齊必要欄位（確認換行不裁切）", relayout=False)
                popup._fit_and_position(preserve_pos=False, avail_rect=avail, dpr_override=dpr)
                popup.show()
                app.processEvents()

                g = popup.geometry()
                assert avail.contains(g), f"Popup {g} escaped {avail} on {ftype} {theme} {scale}"

                # Header & ActionBar strictly inside popup
                hdr_br = popup._header.geometry()
                foot_br = popup._footer.geometry()
                assert hdr_br.right() <= popup.width()
                assert foot_br.right() <= popup.width()
                assert foot_br.bottom() <= popup.height()

                # Send button strictly inside footer
                send_btn_pos = popup._send_btn.mapTo(popup, popup._send_btn.rect().bottomRight())
                assert send_btn_pos.x() <= popup.width()
                assert send_btn_pos.y() <= popup.height()

                # Side option restriction on asym/arch
                vis_sides = popup._groups["side"].visible_values()
                if ftype in ("asym", "arch"):
                    assert vis_sides == ["Rt", "Lt"]
                else:
                    assert len(vis_sides) == 4

                # All visible choice chips stay strictly inside their host width
                for grp in popup._groups.values():
                    if grp.isHidden():
                        continue
                    host_w = grp._flow_host.width()
                    for btn in grp.buttons().values():
                        if not btn.isHidden():
                            assert btn.geometry().right() <= host_w + 1, (
                                f"Chip {btn.text()} clipped: {btn.geometry()} > {host_w}"
                            )

                # All measurement chips inside host width
                for i in range(popup._chips_flow.count()):
                    w_item = popup._chips_flow.itemAt(i).widget()
                    if isinstance(w_item, QPushButton) and not w_item.isHidden():
                        assert w_item.geometry().right() <= popup._chips_host.width() + 1

        # Verify mutual exclusion Quadrant <-> One view only
        popup.switch_tab("mass", relayout=False)
        popup._groups["quadrant"].set(["UOQ"])
        popup._on_quadrant_changed()
        assert popup._groups["hemisphere"].get() is None
        popup._groups["hemisphere"].set("Upper Hemisphere")
        popup._on_hemisphere_changed()
        assert popup._groups["quadrant"].get() == []

        # Verify prominent Rt/Lt SideHero states & prominence
        popup._set_side_banner("Rt", "OCR: R-CC")
        assert popup._side_hero.property("side_state") == "rt"
        assert "Rt." in popup._side_hero.text()
        assert popup._side_hero.height() >= 34

        popup._flip_side()
        assert popup._side_hero.property("side_state") == "lt"
        assert "Lt." in popup._side_hero.text()

        popup._set_side_banner(None, "待機中")
        assert popup._side_hero.property("side_state") == "unknown"
        popup._set_side_banner("Rt", "OCR(視野): R-CC")

        # Verify PID badge + editable PID field override
        assert popup._pid_field.text() == "0291880"
        assert popup._pid_badge.text() == "PID 0291880"
        assert popup._pid_badge.property("tone") == "accent"

        popup._pid_field.edit.setText("9988776")
        popup._on_pid_edited()
        assert popup._pid_badge.text() == "PID 9988776"

        popup._pid_field.edit.setText("")
        popup._on_pid_edited()
        assert popup._pid_badge.text() == "PID 未偵測"
        assert popup._pid_badge.property("tone") == "warning"

        popup._pid_field.edit.setText("0291880")
        popup._on_pid_edited()

        # Verify queue + send payload
        popup._groups["side"].set("Rt")
        popup._groups["depth"].set("middle third")
        popup._dist_field.setText("4.5")
        popup._size_field.setText("1.2")
        popup._groups["shape"].set("oval")
        popup._groups["margin"].set("spiculated")
        popup._groups["density"].set("high density")
        popup._add_to_queue()
        assert len(popup._queue) == 1

        popup._send_to_clipboard()
        assert len(captured) == 1
        meta = decode_payload_meta(captured[0])
        assert meta is not None
        assert meta["studyDate"] == "2026-12-01"
        assert meta["pidCandidates"] == ["0291880"]
        assert len(meta["findings"]) == 1
    finally:
        popup.close()
        app.processEvents()


def test_popup_only_sends_the_selected_pid(monkeypatch, tmp_path) -> None:
    app = _get_qapp()
    captured = []
    monkeypatch.setattr("workstation.ui_popup.set_clipboard_text", captured.append)
    cfg = load_config(tmp_path / "missing.json")
    popup = PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None)
    result = CaptureResult(
        side="Rt", side_source="R-CC",
        pid_candidates=["1111111", "2222222"], viewport_pid_candidates=["1111111"],
    )

    def send_pids():
        popup._queue.append({"type": "asym", "side": "Rt", "distance": "2.5"})
        popup._send_to_clipboard()
        return decode_payload_meta(captured.pop())["pidCandidates"]

    try:
        popup._apply_capture_result(0, result)
        assert popup._pid_field.text() == "1111111"
        assert send_pids() == ["1111111"]

        result.pid_candidates = ["2222222"]
        result.viewport_pid_candidates = []
        popup._apply_capture_result(0, result)
        assert popup._pid_field.text() == ""
        popup._queue.append({"type": "asym", "side": "Rt", "distance": "2.5"})
        popup._send_to_clipboard()
        assert not captured and len(popup._queue) == 1
        assert not popup._other_pid_btn.isHidden()
        popup._other_pid_menu.actions()[0].trigger()
        assert popup._pid_badge.text() == "PID 2222222"
        popup._send_to_clipboard()
        assert decode_payload_meta(captured.pop())["pidCandidates"] == ["2222222"]

        popup._pid_field.setText("3333333")
        popup._on_pid_edited()
        popup._apply_capture_result(0, result)
        assert send_pids() == ["3333333"]
        popup._pid_field.setText(" ")
        popup._ocr_pending = True
        popup._pid_detected = False
        popup._queue.append({"type": "asym", "side": "Rt", "distance": "2.5"})
        popup._send_to_clipboard()
        assert not captured
        popup._apply_capture_result(0, CaptureResult(side="Rt", side_source="R-CC"))
        assert popup._error_banner.isHidden()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
        popup._send_to_clipboard()
        assert not captured and len(popup._queue) == 1
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        popup._send_to_clipboard()
        assert decode_payload_meta(captured.pop())["pidCandidates"] == []
    finally:
        popup.close()
        app.processEvents()


def test_qt_calibrate_dialog_zero_clipping(tmp_path) -> None:
    app = _get_qapp()
    cfg = load_config(tmp_path / "missing.json")
    for avail, dpr in ((QRect(0, 0, 1366, 728), 1.0), (QRect(0, 0, 960, 520), 2.0)):
        dlg = CalibrateDialog(
            None,
            cfg,
            get_cursor_pos=lambda: (200, 200),
            on_saved=lambda _c: None,
            avail_rect=avail,
            dpr_override=dpr,
        )
        dlg.show()
        app.processEvents()
        dlg._pid_layout_cb.setCurrentIndex(dlg._pid_layout_cb.findData("2up"))
        assert dlg._collect_config()["pid_layout"] == "2up"
        g = dlg.geometry()
        assert avail.contains(g), f"CalibrateDialog {g} escaped {avail}"
        save_br = dlg._save_btn.mapTo(dlg, dlg._save_btn.rect().bottomRight())
        assert save_br.x() <= dlg.width()
        assert save_br.y() <= dlg.height()
        dlg.close()
        app.processEvents()
