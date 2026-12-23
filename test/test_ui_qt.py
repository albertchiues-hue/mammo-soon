"""PySide6 Rad Soon UI, high-DPI zero-clipping, and contract tests."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "windows")

import pytest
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


def _contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #RRGGBB colours."""

    def luminance(color: str) -> float:
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _hue(color: str) -> float:
    import colorsys

    return colorsys.rgb_to_hsv(*(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)))[0] * 360


@pytest.mark.parametrize("t", [DARK_THEME, LIGHT_THEME], ids=lambda t: t["name"])
def test_theme_text_is_readable_and_sides_are_distinct(t) -> None:
    # Text on what it is drawn on in build_qss
    pairs = [
        ("text_primary", "surface_base"), ("text_primary", "surface_subtle"), ("text_primary", "surface_hover"),
        ("text_secondary", "surface_base"), ("text_secondary", "surface_subtle"), ("text_secondary", "surface_well"),
        ("text_tertiary", "surface_base"), ("text_tertiary", "surface_subtle"), ("text_inverse", "surface_inverse"),
        ("text_inverse", "surface_inverse_hover"), ("text_inverse", "surface_raised"),
        ("text_on_accent", "accent_soft"), ("accent", "surface_base"), ("accent", "surface_hover"),
        ("success", "success_soft"), ("warning", "warning_soft"), ("danger", "danger_soft"),
        ("side_rt_fg", "side_rt"), ("side_lt_fg", "side_lt"), ("side_rt", "surface_base"), ("side_lt", "surface_base"),
        ("side_rt", "surface_hover"), ("side_lt", "surface_hover"),
        ("text_secondary", "side_rt_soft"), ("text_secondary", "side_lt_soft"),
        ("text_tertiary", "side_rt_soft"), ("text_tertiary", "side_lt_soft"),
    ]
    low = {f"{fg} on {bg}": round(_contrast(t[fg], t[bg]), 2) for fg, bg in pairs if _contrast(t[fg], t[bg]) < 4.5}
    # Side chips are large bold text, for which 3:1 is enough
    assert not {k: v for k, v in low.items() if not (k.startswith("side_") and v >= 3)}, low
    apart = abs(_hue(t["side_rt"]) - _hue(t["side_lt"]))
    assert min(apart, 360 - apart) > 90
    assert min(_contrast(t["border_strong"], t["surface_base"]), _contrast(t["border_focus"], t["surface_base"])) >= 3


def test_rad_soon_tokens_and_no_emojis() -> None:
    for theme in (DARK_THEME, LIGHT_THEME):
        for key, val in theme.items():
            if key == "name":
                continue
            assert val.startswith("#") and len(val) == 7, f"Invalid hex {key}={val}"
    assert set(DARK_THEME) == set(LIGHT_THEME)

    banned_chars = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    for path in (
        ROOT / "workstation" / "ui_theme.py",
        ROOT / "workstation" / "ui_widgets.py",
        ROOT / "workstation" / "ui_popup.py",
        ROOT / "workstation" / "ui_calibrate.py",
        ROOT / "workstation" / "ui_snip.py",
        ROOT / "workstation" / "ui_search_calibrate.py",
        ROOT / "workstation" / "auto_retrieval.py",
        ROOT / "right-pc" / "app" / "ui_theme_color.py",
        ROOT / "right-pc" / "app" / "ui_stats_dialog.py",
        ROOT / "right-pc" / "app" / "ui_main_window.py",
        ROOT / "right-pc" / "app" / "main.py",
    ):
        txt = path.read_text(encoding="utf-8")
        assert not banned_chars.search(txt), f"Unexpected emoji/symbol glyph in {path.name}"


def _popup(tmp_path, theme: str = "dark") -> PopupWindow:
    _get_qapp()
    cfg = {**load_config(tmp_path / "missing.json"), "theme": theme}
    return PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_side_is_shown_by_text_colour_and_position(tmp_path, theme) -> None:
    from workstation.ui_theme import get_theme

    popup, t = _popup(tmp_path, theme), get_theme(theme)
    popup._apply_theme_and_scale(theme, 1.0)
    popup._capture_seq = 1
    try:
        shots = {}
        for side, text in (("Rt", "右乳"), ("Lt", "左乳")):
            popup._apply_capture_result(1, CaptureResult(side=side, side_source="OCR", pid_candidates=["0000123"]))
            popup._fit_and_position(avail_rect=QRect(0, 0, 1920, 1040), dpr_override=1.0)
            popup.show()
            _get_qapp().processEvents()
            assert popup._side_hero.text() == f"{side}. {text}"
            assert popup._header.property("side_state") == side.lower()
            image = popup.grab().toImage()
            top = popup._header.mapTo(popup, popup._header.rect().topLeft())
            y = top.y() + popup._header.height() // 2
            shots[side] = (
                image.pixelColor(top.x() + 3, y).name().upper(),
                image.pixelColor(top.x() + popup._header.width() - 4, y).name().upper(),
            )
        # Orange stripe at the left edge for the right breast, violet at the right edge for the left one
        assert shots["Rt"][0] == t["side_rt"] and shots["Rt"][1] != t["side_rt"]
        assert shots["Lt"][1] == t["side_lt"] and shots["Lt"][0] != t["side_lt"]
        chips = popup._groups["side"].buttons()
        assert (chips["Rt"].text(), chips["Lt"].text()) == ("Rt. 右乳", "Lt. 左乳")
        assert (chips["Rt"].property("side"), chips["Lt"].property("side")) == ("rt", "lt")
    finally:
        popup.close()


def test_banner_always_follows_the_side_that_will_be_sent(tmp_path) -> None:
    popup = _popup(tmp_path)
    popup._capture_seq = 1
    chips = popup._groups["side"].buttons()
    try:
        popup._apply_capture_result(1, CaptureResult(side="Rt", side_source="OCR: R-CC"))
        assert popup._side_badge.text() == "自動"
        chips["Lt"].click()
        assert popup._collect_current_finding()["side"] == "Lt" and popup._side_hero.text() == "Lt. 左乳"
        assert popup._side_badge.text() == "手動" and popup._side_badge.property("tone") == "warning"
        assert "Rt. 右乳 不同" in popup._source_lbl.text()
        chips["Rt"].click()
        assert popup._side_hero.text() == "Rt. 右乳" and popup._source_lbl.text() == "OCR: R-CC"
        popup._flip_side()
        assert popup._groups["side"].get() == "Lt" and popup._side_hero.text() == "Lt. 左乳"
        chips["Multiple, Bilateral"].click()
        assert "雙側" in popup._side_hero.text() and popup._header.property("side_state") == "both"
        chips["Multiple, Bilateral"].click()  # nothing is selected now, whatever OCR said
        assert "side" not in popup._collect_current_finding() and popup._side_hero.text() == "側別未確定"
        assert "Rt. 右乳" in popup._source_lbl.text()
        chips["Multiple, Unilateral"].click()
        assert "單側多發" in popup._side_hero.text() and popup._header.property("side_state") == "unknown"
        assert popup._side_badge.text() == "手動"
    finally:
        popup.close()


@pytest.mark.parametrize("tab", ["asym", "arch"])
def test_banner_follows_when_a_tab_does_not_offer_the_selected_side(tmp_path, tab) -> None:
    popup = _popup(tmp_path)
    popup._capture_seq = 1
    try:
        popup._apply_capture_result(1, CaptureResult(side="Rt", side_source="OCR: R-CC"))
        popup._groups["side"].buttons()["Multiple, Bilateral"].click()
        popup.switch_tab(tab)
        assert "side" not in popup._collect_current_finding() and popup._side_hero.text() == "側別未確定"
        popup._groups["side"].buttons()["Lt"].click()
        popup.switch_tab("mass")
        assert popup._groups["side"].get() == "Lt" and popup._side_hero.text() == "Lt. 左乳"
    finally:
        popup.close()


@pytest.mark.parametrize("choice", ["Lt", "Multiple, Bilateral", "flip"])
def test_side_chosen_before_recognition_ends_is_kept(tmp_path, choice) -> None:
    popup = _popup(tmp_path)
    popup._capture_seq = 1
    try:
        if choice == "flip":
            popup._groups["side"].buttons()["Rt"].click()
            popup._flip_side()
            choice = "Lt"
        else:
            popup._groups["side"].buttons()[choice].click()
        popup._apply_capture_result(1, CaptureResult(side="Rt", side_source="OCR: R-CC"))
        assert popup._groups["side"].get() == choice
        assert popup._side_badge.text() == "手動" and popup._side_hero.text() != "Rt. 右乳"
        if choice == "Lt":
            assert popup._side_badge.property("tone") == "warning" and "不同" in popup._source_lbl.text()
        popup._side_chosen = False  # the next picture
        popup._apply_capture_result(1, CaptureResult(side="Rt", side_source="OCR: R-CC"))
        assert popup._groups["side"].get() == "Rt" and popup._side_hero.text() == "Rt. 右乳"
    finally:
        popup.close()


def test_entered_values_are_large_and_not_cut_off(tmp_path) -> None:
    from PySide6.QtGui import QFontMetrics

    popup = _popup(tmp_path)
    try:
        for ftype in ("mass", "calc"):
            popup.switch_tab(ftype, relayout=False)
            popup._fit_and_position(avail_rect=QRect(0, 0, 1920, 1040), dpr_override=1.0)
            popup.show()
            _get_qapp().processEvents()
            for field, value in (
                (popup._dist_field, "12.5"), (popup._size_field, "10.2"), (popup._date_field, "2026-12-01"),
                (popup._pid_field, "0000123456"),
            ):
                if field.isHidden():
                    continue
                font = field.edit.font()
                assert font.pixelSize() >= 20 and font.bold()
                assert field._wrap.height() >= 40
                assert QFontMetrics(font).horizontalAdvance(value) < field.edit.width() - 8
    finally:
        popup.close()


def test_queued_findings_show_their_side(tmp_path) -> None:
    from workstation.ui_widgets import RsBadge

    popup = _popup(tmp_path)
    try:
        popup._queue = [{"type": "arch", "side": s} for s in ("Rt", "Lt", "Multiple, Bilateral")]
        popup._render_queue(relayout=False)
        rows = [popup._queue_list_lay.itemAt(i).widget().findChildren(RsBadge)[1] for i in range(3)]
        assert [(b.text(), b.property("tone")) for b in rows] == [
            ("Rt. 右乳", "rt"), ("Lt. 左乳", "lt"), ("雙側", "neutral"),
        ]
    finally:
        popup.close()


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
    result = CaptureResult(side="Rt", side_source="R-CC", pid_candidates=["1111111", "2222222"])

    def send_pids():
        popup._queue.append({"type": "asym", "side": "Rt", "distance": "2.5"})
        popup._send_to_clipboard()
        return decode_payload_meta(captured.pop())["pidCandidates"]

    try:
        popup._apply_capture_result(0, result)
        assert popup._pid_field.text() == "1111111"
        assert send_pids() == ["1111111"]

        # A PID read anywhere on screen is pre-filled; the rest stay selectable
        result.pid_candidates = ["2222222", "3333333"]
        popup._apply_capture_result(0, result)
        assert popup._pid_field.text() == "2222222"
        assert not popup._other_pid_btn.isHidden()
        assert [a.text() for a in popup._other_pid_menu.actions()] == ["3333333"]
        popup._other_pid_menu.actions()[0].trigger()
        assert popup._pid_badge.text() == "PID 3333333"
        assert send_pids() == ["3333333"]

        popup._pid_field.setText("4444444")
        popup._on_pid_edited()
        popup._apply_capture_result(0, result)
        assert send_pids() == ["4444444"]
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


def _meas(value_cm: str, scope: str) -> MeasurementCandidate:
    mm = float(value_cm) * 10
    return MeasurementCandidate(
        value_cm=value_cm, raw_text=f"{mm:g} mm(Act)", unit="mm", raw_value=mm,
        cx=100.0, cy=100.0, dist_to_cursor=20.0, scope=scope, is_act=True,
    )


def _popup_with(tmp_path, *measurements: MeasurementCandidate) -> PopupWindow:
    cfg = load_config(tmp_path / "missing.json")
    popup = PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None)
    popup._apply_capture_result(0, CaptureResult(side="Rt", side_source="R-CC", measurements=list(measurements)))
    return popup


def test_auto_fill_uses_only_current_image_readings(tmp_path) -> None:
    app = _get_qapp()
    # 3.9 cm is on the cursor image; 4.8 cm elsewhere is only a candidate chip
    popup = _popup_with(tmp_path, _meas("3.9", "viewport"), _meas("4.8", "same_side"))
    try:
        popup.switch_tab("calc", relayout=False)
        assert popup._dist_field.text() == "3.9"
        popup._reset_current_fields(relayout=False)
        popup.switch_tab("mass", relayout=False)
        assert (popup._size_field.text(), popup._dist_field.text()) == ("3.9", "")
        assert popup._chips_flow.count() == 2

        popup._measurements = [_meas("4.8", "same_side"), _meas("2.5", "monitor")]
        popup._reset_current_fields(relayout=False)
        popup._auto_fill_measurements()
        assert (popup._size_field.text(), popup._dist_field.text()) == ("", "")
    finally:
        popup.close()
        app.processEvents()


def test_choosing_one_of_two_readings_fills_the_other(tmp_path) -> None:
    app = _get_qapp()
    popup = _popup_with(tmp_path, _meas("1.2", "viewport"), _meas("4.5", "viewport"))
    try:
        popup.switch_tab("mass", relayout=False)
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "4.5")

        # Explicit Size on the larger reading moves the other one to Distance
        popup._chip_target_seg.set_current("size")
        popup._apply_chip("4.5")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("4.5", "1.2")

        # Distance typed by hand is never changed by a later pairing
        popup._dist_field.edit.setText("6.0")
        popup._dist_field.edit.textEdited.emit("6.0")
        popup._apply_chip("1.2")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "6.0")

        # Auto mode: first pick is the size, the next one the distance
        popup._reset_current_fields(relayout=False)
        popup._chip_target_seg.set_current("auto")
        popup._apply_chip("4.5")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("4.5", "1.2")
        popup._apply_chip("1.2")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("4.5", "1.2")
        assert popup._manual == {"size": True, "distance": True}

        # Distance chosen first pairs the size
        popup._reset_current_fields(relayout=False)
        popup._chip_target_seg.set_current("distance")
        popup._apply_chip("1.2")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("4.5", "1.2")

        # Swapping auto-filled values protects both: a later Size pick leaves Distance alone
        popup._reset_current_fields(relayout=False)
        popup._auto_fill_measurements()
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "4.5")
        popup._swap_size_distance()
        assert (popup._size_field.text(), popup._dist_field.text()) == ("4.5", "1.2")
        assert popup._manual == {"size": True, "distance": True}
        popup._chip_target_seg.set_current("size")
        popup._apply_chip("1.2")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "1.2")

        # Three readings: no automatic pairing
        popup._measurements += [_meas("2.0", "same_side"), _meas("3.0", "viewport")]
        popup._reset_current_fields(relayout=False)
        popup._chip_target_seg.set_current("size")
        popup._apply_chip("1.2")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "")
    finally:
        popup.close()
        app.processEvents()


def test_switching_tabs_keeps_a_swapped_single_reading(tmp_path) -> None:
    app = _get_qapp()
    popup = _popup_with(tmp_path, _meas("1.2", "viewport"))
    try:
        popup.switch_tab("mass", relayout=False)
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "")
        popup._swap_size_distance()
        assert (popup._size_field.text(), popup._dist_field.text()) == ("", "1.2")
        popup.switch_tab("calc", relayout=False)
        popup.switch_tab("mass", relayout=False)
        assert (popup._size_field.text(), popup._dist_field.text()) == ("", "1.2")
    finally:
        popup.close()
        app.processEvents()


def test_pairing_never_fills_a_reading_from_another_image(tmp_path) -> None:
    app = _get_qapp()
    popup = _popup_with(tmp_path, _meas("1.2", "viewport"), _meas("4.5", "same_side"))
    try:
        popup.switch_tab("mass", relayout=False)
        popup._reset_current_fields(relayout=False)
        popup._chip_target_seg.set_current("size")
        popup._apply_chip("1.2")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "")
        # The other image's reading stays available for an explicit pick
        popup._chip_target_seg.set_current("distance")
        popup._apply_chip("4.5")
        assert (popup._size_field.text(), popup._dist_field.text()) == ("1.2", "4.5")
    finally:
        popup.close()
        app.processEvents()


def test_screen_is_grabbed_before_popup_is_shown(monkeypatch, tmp_path) -> None:
    """Otherwise OCR reads the popup itself (e.g. its PID placeholder) and misses what it covers."""
    app = _get_qapp()
    order = []
    cfg = load_config(tmp_path / "missing.json")
    popup = PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None)

    def fake_grab(mx, my):
        order.append(("grab", popup.isVisible()))
        raise RuntimeError("no screen in test")

    monkeypatch.setattr("workstation.ui_popup.grab_monitor_at", fake_grab)
    try:
        popup.trigger_at_cursor(200, 200)
        assert order == [("grab", False)] and popup.isVisible()
        # Triggering again while open hides the popup before grabbing
        popup.trigger_at_cursor(220, 220)
        assert not popup.isVisible()
        for _ in range(40):
            app.processEvents()
            if len(order) == 2:
                break
            time.sleep(0.01)
        assert order[1] == ("grab", False)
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
        assert "pid_layout" not in dlg._collect_config() and "ocr_mode" not in dlg._collect_config()
        g = dlg.geometry()
        assert avail.contains(g), f"CalibrateDialog {g} escaped {avail}"
        save_br = dlg._save_btn.mapTo(dlg, dlg._save_btn.rect().bottomRight())
        assert save_br.x() <= dlg.width()
        assert save_br.y() <= dlg.height()
        dlg.close()
        app.processEvents()


# ---------------------------------------------------------------- staged findings belong to one patient


class _TwoPatients:
    """A popup whose captures show whichever patient the test puts on the (synthetic) screen."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.sent: list[dict] = []
        self.questions: list[str] = []
        self.answer = QMessageBox.StandardButton.No
        monkeypatch.setattr(
            "workstation.ui_popup.set_clipboard_text", lambda text: self.sent.append(decode_payload_meta(text))
        )
        monkeypatch.setattr("workstation.ui_popup.grab_monitor_at", lambda *_a: None)
        monkeypatch.setattr(PopupWindow, "_ocr_worker", lambda *_a: None)

        def question(_parent, _title, text, *_a):
            self.questions.append(text)
            return self.answer

        monkeypatch.setattr(QMessageBox, "question", question)
        cfg = {**load_config(tmp_path / "missing.json"), "transport": "clipboard"}
        self.popup = PopupWindow(config_getter=lambda: cfg, on_open_settings=lambda: None)

    def capture(self, pid: str, date: str = "2026-12-01") -> None:
        self.popup.hide()
        self.popup.trigger_at_cursor(10, 10)
        self.read(pid, date)

    def read(self, pid: str, date: str = "2026-12-01") -> None:
        self.popup._apply_capture_result(
            self.popup._capture_seq,
            CaptureResult(side="Rt", side_source="R-CC", study_date=date, pid_candidates=[pid] if pid else []),
        )

    def fill(self, distance: str = "2.5") -> None:
        self.popup.switch_tab("arch")
        self.popup._groups["side"].set("Rt")
        self.popup._groups["quadrant"].set(["UOQ"])
        self.popup._groups["depth"].set("middle third")
        self.popup._dist_field.setText(distance)

    def stage(self, distance: str = "2.5") -> int:
        self.fill(distance)
        self.popup._add_to_queue()
        return len(self.popup._queue)


@pytest.fixture
def two_patients(tmp_path, monkeypatch):
    _get_qapp()
    bench = _TwoPatients(tmp_path, monkeypatch)
    yield bench
    bench.popup._queue.clear()
    bench.popup.close()


def test_findings_staged_for_one_patient_are_never_sent_with_another(two_patients) -> None:
    b = two_patients
    b.capture("1111111")
    assert b.stage() == 1
    b.popup.hide()  # Esc
    assert b.popup.has_staged_findings and not b.popup.in_use

    b.capture("2222222")
    assert "1111111" in b.popup._error_banner._text_lbl.text() and "PID 1111111" in b.popup._queue_title.text()
    b.popup._send_to_clipboard()  # only the staged finding
    b.fill("3.5")
    b.popup._send_to_clipboard()  # with a finding of the second patient
    assert b.stage("3.5") == 1  # nor may one be added to them
    assert b.sent == [] and b.questions == [] and len(b.popup._queue) == 1

    # Back at the first patient they can be sent, with the first patient's number
    b.capture("1111111")
    assert b.popup._error_banner.isHidden()
    b.popup._send_to_clipboard()
    assert [m["pidCandidates"] for m in b.sent] == [["1111111"]] and not b.popup.has_staged_findings


def test_clearing_the_staged_findings_frees_the_next_patient(two_patients) -> None:
    b = two_patients
    b.capture("1111111")
    b.stage()
    b.capture("2222222")
    b.popup._clear_queue()
    assert b.popup._error_banner.isHidden() and b.popup._queue_case is None
    assert b.stage("3.5") == 1
    b.popup._send_to_clipboard()
    assert b.sent[0]["pidCandidates"] == ["2222222"]
    assert [f["distance"] for f in b.sent[0]["findings"]] == ["3.5"]


def test_correcting_the_chart_number_in_one_capture_keeps_its_findings(two_patients) -> None:
    b = two_patients
    b.capture("1111117")
    b.stage()
    b.popup._select_pid("1111111")
    b.answer = QMessageBox.StandardButton.Yes
    b.popup._send_to_clipboard()
    assert b.sent[0]["pidCandidates"] == ["1111111"] and len(b.questions) == 1
    assert "1111117" in b.questions[0] and "1111111" in b.questions[0]


@pytest.mark.parametrize("how", ["typed", "candidate"])
def test_changed_chart_number_does_not_take_the_staged_findings_along(two_patients, how) -> None:
    """Same capture: the findings were staged for 1111111, then the field shows another number."""
    b = two_patients
    b.capture("1111111")
    b.stage()
    if how == "typed":
        b.popup._pid_field.setText("2222222")
        b.popup._on_pid_edited()
    else:
        b.popup._select_pid("2222222")
    assert "1111111" in b.popup._error_banner._text_lbl.text() and "PID 1111111" in b.popup._queue_title.text()
    b.popup._send_to_clipboard()
    assert b.stage("3.5") == 1
    assert b.sent == [] and len(b.questions) == 2  # answered No

    b.popup.hide()
    b.popup.trigger_at_cursor(10, 10)  # the change that was not confirmed is not taken over either
    b.read("2222222")
    b.fill()
    b.popup._send_to_clipboard()
    assert b.sent == [] and len(b.questions) == 2 and b.popup._queue_case[0] == "1111111"

    b.capture("1111111")
    b.popup._send_to_clipboard()
    assert b.sent[0]["pidCandidates"] == ["1111111"]


def test_changing_the_number_back_or_confirming_once_needs_no_more_questions(two_patients) -> None:
    b = two_patients
    b.capture("1111111")
    b.stage()
    b.popup._select_pid("2222222")
    b.popup._select_pid("1111111")
    assert b.popup._error_banner.isHidden() and b.stage("3.5") == 2 and not b.questions
    b.popup._select_pid("1111112")
    b.answer = QMessageBox.StandardButton.Yes
    assert b.stage("4.5") == 3 and len(b.questions) == 1 and "PID 1111112" in b.popup._queue_title.text()
    b.popup._send_to_clipboard()
    assert b.sent[0]["pidCandidates"] == ["1111112"] and len(b.questions) == 1


def test_number_read_while_the_question_is_open_is_not_covered_by_the_answer(two_patients, monkeypatch) -> None:
    b = two_patients
    b.capture("1111111")
    b.stage()
    b.popup._select_pid("2222222")

    def question(*_a):
        b.popup._pid_field.setText("3333333")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", question)
    b.popup._send_to_clipboard()
    assert b.sent == [] and b.popup._queue_case[0] == "1111111"


def test_findings_staged_before_the_number_was_read_get_the_number_of_that_capture(two_patients) -> None:
    b = two_patients
    b.popup.hide()
    b.popup.trigger_at_cursor(10, 10)
    b.stage()  # recognition is still running
    b.read("1111111")
    b.popup.hide()
    b.capture("2222222")
    b.popup._send_to_clipboard()
    assert b.sent == [] and "1111111" in b.popup._error_banner._text_lbl.text() and not b.questions


def test_same_number_without_leading_zeros_is_asked_about_not_refused(two_patients) -> None:
    b = two_patients
    b.capture("0012345")
    b.stage()
    b.capture("12345")
    b.popup._send_to_clipboard()
    assert b.sent == [] and len(b.questions) == 1 and "0012345" in b.questions[0]
    b.answer = QMessageBox.StandardButton.Yes
    b.popup._send_to_clipboard()
    assert b.sent[0]["pidCandidates"] == ["12345"]


@pytest.mark.parametrize(
    ("first", "second"),
    [(("", "2026-12-01"), ("2222222", "2026-12-01")), (("1111111", "2026-12-01"), ("1111111", "2025-12-01"))],
    ids=["chart number was not read", "another study date"],
)
def test_unclear_owner_of_staged_findings_has_to_be_confirmed(two_patients, first, second) -> None:
    b = two_patients
    b.capture(*first)
    b.stage()
    b.capture(*second)
    b.popup._send_to_clipboard()
    assert len(b.questions) == 1 and b.sent == [] and len(b.popup._queue) == 1
    b.answer = QMessageBox.StandardButton.Yes
    b.popup._send_to_clipboard()
    assert b.sent[0]["pidCandidates"] == [second[0]]


def test_staged_findings_wait_for_the_chart_number_of_the_next_capture(two_patients) -> None:
    b = two_patients
    b.capture("1111111")
    b.stage()
    b.popup.hide()
    b.popup.trigger_at_cursor(10, 10)  # not read yet
    b.popup._send_to_clipboard()
    assert b.sent == [] and "等待病歷號" in b.popup._error_banner._text_lbl.text()
    b.read("")  # nothing found: a blank number would bypass the check on the right PC
    b.popup._send_to_clipboard()
    assert b.sent == [] and "填入病歷號" in b.popup._error_banner._text_lbl.text() and not b.questions


def test_window_counts_as_in_use_while_hidden_for_a_grab(two_patients, monkeypatch) -> None:
    b = two_patients
    monkeypatch.setattr("workstation.ui_popup.SnipOverlay", lambda *_a: None)
    b.capture("1111111")
    b.popup.trigger_at_cursor(20, 20)  # hidden, grabs the screen a moment later
    assert not b.popup.isVisible() and b.popup.in_use
    b.capture("1111111")
    b.popup._start_snip()
    assert not b.popup.isVisible() and b.popup.in_use
    b.popup._apply_snip_result(None)
    b.popup.hide()
    assert not b.popup.in_use


@pytest.mark.parametrize("broken", ["ocr", "overlay"])
def test_failed_region_recognition_brings_the_window_back(two_patients, monkeypatch, broken) -> None:
    b, app = two_patients, _get_qapp()
    marked = []

    def fail(*_a):
        raise RuntimeError("no screen")

    def overlay(_parent, _x, _y, done):
        if broken == "overlay":
            fail()
        marked.append(done)

    monkeypatch.setattr("workstation.ui_popup.SnipOverlay", overlay)
    monkeypatch.setattr("workstation.ui_popup.ocr_region_snip", fail)
    monkeypatch.setattr("workstation.ui_popup._REGRAB_DELAY_MS", 0)
    b.capture("1111111")
    b.popup._start_snip()
    for done in marked:
        done((0, 0, 50, 50))
    for _ in range(200):
        app.processEvents()
        if b.popup.isVisible():
            break
        time.sleep(0.01)
    assert b.popup.isVisible() and "框選辨識失敗" in b.popup._error_banner._text_lbl.text()
    b.popup.hide()
    assert not b.popup.in_use


def test_region_result_of_an_older_capture_is_dropped(two_patients, monkeypatch) -> None:
    b, app = two_patients, _get_qapp()
    monkeypatch.setattr("workstation.ui_popup.SnipOverlay", lambda *_a: None)
    b.capture("1111111")
    b.popup._start_snip()
    old = b.popup._capture_seq
    b.capture("2222222")
    b.popup._snip_done.emit(old, ([_meas("9.9", "viewport")], []))
    app.processEvents()
    assert not b.popup._measurements and b.popup._size_field.text() == b.popup._dist_field.text() == ""


def test_closed_overlay_counts_as_cancelled() -> None:
    from workstation.ui_snip import SnipOverlay

    _get_qapp()
    done = []
    overlay = SnipOverlay(None, 10, 10, done.append)
    overlay.close()
    assert done == [None]
