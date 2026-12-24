"""Tests for Right-PC chromatic Rad Soon app: BI-RADS report, ODT export, report_api, SQLite stats, and Qt UI."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import re
import sqlite3
import sys
import threading
import urllib.parse
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "windows")

import pytest
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

from app import config as rp_config
from app.odt_exporter import (
    _bullet_checkbox_set,
    _inline_checkbox_set,
    generate_odt_bytes,
    resolve_template_path,
)
from app.report_api_client import (
    build_local_save_filename,
    build_odt_upload_filename,
    build_state_filename,
    load_report_state,
    upload_report_and_state,
)
from app.report_generator import build_form_data, density_line, generate_birads_report, validate_all_findings
from app.stats_store import StatsStore
from app.ui_main_window import RightPcMainWindow
from app.ui_stats_dialog import StatsDialog
from app.ui_theme_color import DARK_COLOR_THEME, LIGHT_COLOR_THEME
from bridge import mammo_ris_inject
from workstation.schema import encode_payload


@pytest.fixture(autouse=True)
def _no_real_sync_folder(monkeypatch):
    """Never read this PC's real prior-sync share; tests that need one set their own."""
    from bridge import prior_sync

    monkeypatch.setattr(prior_sync, "configured_folder", lambda: None)


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setStyle("Fusion")
    return app


# ---------------------------------------------------------------------------
# 1. BI-RADS English text report generation parity
# ---------------------------------------------------------------------------
def test_birads_report_parity_all_types_and_assoc() -> None:
    assert generate_birads_report([], {}) == ""

    mass = {
        "type": "mass",
        "side": "Rt",
        "quadrant": ["UOQ", "UIQ"],
        "depth": "middle third",
        "distance": "4.5",
        "size": "1.2",
        "shape": "oval",
        "margin": "spiculated",
        "density": "high density",
    }
    report_mass = generate_birads_report([mass], {})
    assert report_mass == "\n".join(
        [
            "> Right breast: A 1.2 cm, oval, spiculated, high density mass in the upper outer quadrant and upper inner quadrant, at the middle third, approximately 4.5 cm from the nipple.",
            "> Left breast: No suspicious mass lesion, microcalcification, architectural distortion are found.",
            "> No enlarged lymph nodes are found in the bilateral axilla.",
            "",
            "> ASSESSMENT: BI-RADS 0 - Incomplete.",
            "> RECOMMENDATION: Spot compression view and ultrasound of UOQ/UIQ of right breast are recommended.",
        ]
    )

    calc = {
        "type": "calc",
        "side": "Lt",
        "hemisphere": "Outer Hemisphere",
        "depth": "anterior third",
        "distance": "2.1",
        "distribution": "grouped",
        "morphology": "fine pleomorphic",
    }
    asym = {
        "type": "asym",
        "side": "Rt",
        "quadrant": ["LOQ"],
        "depth": "posterior third",
        "distance": "5.0",
        "asymType": "focal asymmetry",
    }
    arch = {
        "type": "arch",
        "side": "Lt",
        "quadrant": ["Subareolar"],
        "depth": "anterior third",
        "distance": "1.5",
    }
    assoc = {
        "item5-enabled": True,
        "item5-side": "Rt",
        "item5-detail": ["skin retraction", "nipple retraction"],
        "item6-enabled": True,
        "item6-side": "Lt",
        "item9-enabled": True,
        "item9-text": "Dense parenchyma.",
    }
    multi = generate_birads_report([calc, asym, arch], assoc)
    assert "> Left breast: Fine pleomorphic calcifications with grouped distribution in the outer hemisphere, at the anterior third, approximately 2.1 cm from the nipple." in multi
    assert "> Right breast: Focal asymmetry in the lower outer quadrant, at the posterior third, approximately 5.0 cm from the nipple." in multi
    assert "> Left breast: Architectural distortion in the subareolar region, at the anterior third, approximately 1.5 cm from the nipple." in multi
    assert "> Associated findings: right skin retraction; right nipple retraction; left enlarged axillary lymph node." in multi
    assert "> Other findings: Dense parenchyma." in multi
    # Bilateral findings -> no contralateral negative line; item6 enabled -> no negative LN line
    assert "No enlarged lymph nodes" not in multi
    assert "No suspicious mass lesion, microcalcification" not in multi
    assert "> Right breast: No suspicious mass lesion, microcalcification, architectural distortion are found." in generate_birads_report([calc], {})
    assert "Ultrasound of the left axilla" in multi

    # Associated-only case -> bilateral no-finding statement included
    assoc_only = generate_birads_report([], {"item7-enabled": True, "item7-side": "Rt"})
    assert "> Associated findings: right solitary dilated duct." in assoc_only
    assert "> No abnormal mass lesion, suspicious microcalcification, architectural distortion are found in the bilateral breast." in assoc_only
    assert "> RECOMMENDATION: Additional imaging evaluation is recommended." in assoc_only


# ---------------------------------------------------------------------------
# 2. ODT generation parity & multi-page merging
# ---------------------------------------------------------------------------
def test_odt_generation_single_and_multipage_parity() -> None:
    tpl = resolve_template_path()
    assert tpl.is_file()

    mass = {
        "type": "mass",
        "side": "Rt",
        "quadrant": ["UOQ"],
        "depth": "middle third",
        "distance": "4.5",
        "size": "1.8",
        "shape": "oval",
        "margin": "spiculated",
        "density": "high density",
    }
    calc = {
        "type": "calc",
        "side": "Lt",
        "hemisphere": "Outer Hemisphere",
        "depth": "anterior third",
        "distance": "2.1",
        "distribution": "grouped",
        "morphology": "punctate",
    }
    assert _inline_checkbox_set(mass, {}) == {3, 7, 18, 25, 26}
    assert _bullet_checkbox_set(mass, {}) == {0, 4, 6}
    assert _bullet_checkbox_set(calc, {}) == {0, 10, 11, 12}  # punctate maps to amorphous (12)

    pinfo = {
        "patientId": "0291880",
        "patientName": "王小明",
        "nationalId": "A123456789",
        "foreignId": "AC12345678",
        "birthDate": "1975-05-06",
        "examDate": "2026-12-15",
        "hospital": rp_config.resolve_hospital_for_exam_code("HMAMM041A21001"),  # blank hospital rule
        "radiologist": "邱則誠醫師",
    }
    assert pinfo["hospital"] == ""
    assoc = {"item5-enabled": True, "item5-side": "Rt", "item9-enabled": True, "item9-text": "Extra note <ok>"}
    fd = build_form_data([mass, calc], assoc, pinfo["birthDate"], pinfo["examDate"])

    odt_bytes = generate_odt_bytes([mass, calc], fd, pinfo)
    with zipfile.ZipFile(io.BytesIO(odt_bytes), "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        cxml = zf.read("content.xml").decode("utf-8")

    # 2 findings + 2 active assoc items (5 and 9) = 4 pages => 3 page breaks
    assert 'style:name="P21pb"' in cxml
    assert cxml.count('text:style-name="P21pb"') == 3
    assert "王小明" in cxml
    assert "病歷號：0291880" in cxml
    assert "64年" in cxml  # 1975 - 1911
    assert "Extra note &lt;ok&gt;" in cxml
    assert "羅東博愛醫院" not in cxml  # HMAMM041A21001 cleared hospital
    for ch in "A123456789":
        assert f">{ch}</text:p>" in cxml


# ---------------------------------------------------------------------------
# 3. report_api.php upload & action=load round-trip
# ---------------------------------------------------------------------------
def test_report_api_upload_and_load_roundtrip() -> None:
    assert build_odt_upload_filename("2026-12-15", "0291880") == "20261215_0291880_mammo.odt"
    assert build_local_save_filename("0291880", "2026-12-15") == "MMReport_0291880_2026-12-15.odt"
    assert build_state_filename("HX-123", "0291880") == "HX-123_0291880.json"

    saved_requests: list[dict] = []
    saved_states: dict[tuple[str, str, str], dict] = {}

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            saved_requests.append(body)
            state = body["state"]
            src = state["source"]
            saved_states[(src["accessionNumber"], src["patientId"], body["examname"])] = state
            resp = json.dumps({"ok": True, "saved_path": "/srv/mammo_docx/" + body["filename"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            key = (
                qs.get("accession_number", [""])[0],
                qs.get("patient_id", [""])[0],
                qs.get("examname", [""])[0],
            )
            if key not in saved_states:
                resp = json.dumps({"ok": False, "error": "not found"}).encode("utf-8")
                self.send_response(404)
            else:
                resp = json.dumps({"ok": True, "state": saved_states[key]}).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        api_url = f"http://127.0.0.1:{srv.server_port}/report_api.php"
        pinfo = {
            "accessionNumber": "HX-260301197",
            "patientId": "0291880",
            "patientName": "王小明",
            "nationalId": "A123456789",
            "foreignId": "",
            "birthDate": "1975-05-06",
            "examDate": "2026-12-15",
            "hospital": rp_config.DEFAULT_HOSPITAL,
            "radiologist": "邱則誠醫師",
        }
        findings = [{"type": "arch", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "3.0"}]
        fd = build_form_data(findings, {}, pinfo["birthDate"], pinfo["examDate"])
        odt_bytes = generate_odt_bytes(findings, fd, pinfo)
        res = upload_report_and_state(api_url, odt_bytes, pinfo, findings, fd, "> Right breast: ...")
        assert res["ok"] is True
        assert saved_requests[0]["examname"] == "mammo"
        assert saved_requests[0]["filename"] == "20261215_0291880_mammo.odt"
        assert saved_requests[0]["state_filename"] == "HX-260301197_0291880.json"
        assert base64.b64decode(saved_requests[0]["file_base64"]) == odt_bytes

        loaded = load_report_state(api_url, "HX-260301197", "0291880")
        assert loaded is not None
        assert loaded["source"]["nationalId"] == "A123456789"
        assert loaded["review"]["textReport"] == "> Right breast: ..."
        assert load_report_state(api_url, "MISSING", "0291880") is None
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 4. StatsStore patient deduplication, date range & zero PII
# ---------------------------------------------------------------------------
def test_stats_store_deduplication_positive_rate_and_no_pii(tmp_path: Path) -> None:
    db_path = tmp_path / "stats.db"
    store = StatsStore(db_path)

    # Same patient with leading zero variance + re-save + multiple lesions -> 1 unique patient
    assert store.record_save(
        "0291880", accession_no="HX1", exam_date="2026-12-15", save_date="2026-12-15", is_positive=True, finding_count=2
    )
    assert store.record_save(
        "291880", accession_no="HX1", exam_date="2026-12-15", save_date="2026-12-15", is_positive=True, finding_count=3
    )
    # Second patient (positive) on 2026-12-15
    assert store.record_save(
        "0333444", accession_no="HX2", exam_date="2026-12-14", save_date="2026-12-15", is_positive=True, finding_count=1
    )
    # Third & fourth patients (negative screening cases) on 2026-12-16
    assert store.record_save(
        "0555666", accession_no="HX3", exam_date="2026-12-16", save_date="2026-12-16", is_positive=False, finding_count=0
    )
    assert store.record_save(
        "0777888", accession_no="HX4", exam_date="2026-12-16", save_date="2026-12-16", is_positive=False, finding_count=0
    )

    today_cnt, sess_cnt = store.get_today_and_session_counts("2026-12-15")
    assert today_cnt == 2
    assert sess_cnt == 4  # 4 unique patients across session

    summary = store.query_range("2026-12-15", "2026-12-16", date_field="save_date")
    assert summary.unique_patients == 4
    assert summary.positive_patients == 2
    assert summary.negative_patients == 2
    assert summary.positive_rate == pytest.approx(50.0)
    assert summary.unique_exams == 4
    assert summary.total_lesions == 4  # 3 (updated from 2) + 1 + 0 + 0
    assert [r.stat_date for r in summary.daily_rows] == ["2026-12-16", "2026-12-15"]

    exam_summary = store.query_range("2026-12-14", "2026-12-14", date_field="exam_date")
    assert exam_summary.unique_patients == 1
    assert exam_summary.positive_patients == 1

    # Verify zero PII columns (no name, nationalId, birthDate) in SQLite schema
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(report_saves)").fetchall()}
    assert "patient_name" not in cols
    assert "national_id" not in cols
    assert "birth_date" not in cols


# ---------------------------------------------------------------------------
# 5. Chromatic Qt UI tests: themes, zero clipping, clipboard/RIS/ODT/Stats
# ---------------------------------------------------------------------------
def _is_chromatic(hex_color: str) -> bool:
    c = hex_color.strip().lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return max(r, g, b) - min(r, g, b) > 10


def test_chromatic_theme_tokens() -> None:
    for theme in (LIGHT_COLOR_THEME, DARK_COLOR_THEME):
        assert _is_chromatic(theme["accent"])
        assert _is_chromatic(theme["success"])
        assert _is_chromatic(theme["warning"])
        assert _is_chromatic(theme["danger"])
        assert _is_chromatic(theme["lesion_mass"])
        assert _is_chromatic(theme["lesion_calc"])


def test_right_pc_main_window_workflows_and_zero_clipping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _get_qapp()
    store = StatsStore(tmp_path / "stats.db")
    cfg = dict(rp_config.DEFAULT_CONFIG)
    cfg["theme"] = "light"

    copied: list[str] = []
    uploaded: list[dict] = []
    inject_calls: list[dict] = []

    ris_state = {
        "ok": True,
        "bridgeRunning": True,
        "agentVersion": 7,
        "patientId": "0291880",
        "accessionNo": "HX-260301197",
        "patientName": "王小明",
        "nationalId": "A123456789",
        "birthDate": "1975-05-06",
        "examDate": "2026-12-15",
        "examCode": "HMAMM041A21001",
        "orderName": "乳房攝影（篩檢）",
        "doctorName": "邱則誠",
        "techName": "林技師",
        "remark": "病人左側曾開刀，請注意疤痕",
        "demographicsComplete": True,
    }

    def fake_upload(api_url, odt_bytes, pinfo, findings, form_data, text_report, **_kw):
        uploaded.append({"url": api_url, "odt_len": len(odt_bytes), "pinfo": pinfo, "findings": findings})
        return {"ok": True}

    def fake_inject(text, pid, mode="mammo_replace", expected_accession=None, expected_existing_hash=None, staged=()):
        inject_calls.append({"text": text, "pid": pid, "mode": mode, "acc": expected_accession, "hash": expected_existing_hash})
        if mode == "mammo_replace":
            return mammo_ris_inject.InjectResult(
                ok=False,
                error="ANCHOR_NOT_FOUND",
                message="已有內容",
                raw={"actualPatientId": pid, "actualAccession": "HX-260301197", "existingLen": 20, "existingHash": "h123", "hasLine1": True},
            )
        return mammo_ris_inject.InjectResult(ok=True, message="OK", raw={"actualPatientId": pid, "mode": mode})

    win = RightPcMainWindow(
        config_getter=lambda: cfg,
        stats_store=store,
        on_config_changed=lambda c: cfg.update(c),
        ris_demographics_reader=lambda: dict(ris_state),
        ris_injector=fake_inject,
        report_uploader=fake_upload,
        report_loader=lambda *_a, **_kw: None,
        clipboard_writer=copied.append,
    )

    try:
        # 1) Mismatch interception when PACS PID != RIS PID
        mismatch_payload = encode_payload(
            [{"type": "mass", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "4.5", "size": "1.2", "shape": "oval", "margin": "spiculated", "density": "high density"}],
            study_date="2026-12-15",
            pid_candidates=["9999999"],
        )
        assert win.apply_workstation_payload(mismatch_payload) is False
        assert not win._mismatch_banner.isHidden()
        assert len(win.all_finding_cards()) == 0

        # 2) Matching payload -> populates RIS demographics (including nationalId, birthDate, blank hospital for HMAMM041A21001)
        good_payload = encode_payload(
            [{"type": "mass", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "4.5", "size": "1.2", "shape": "oval", "margin": "spiculated", "density": "high density"}],
            study_date="2026-12-15",
            pid_candidates=["291880"],  # leading zero difference must still match
        )
        assert win.apply_workstation_payload(good_payload) is True
        assert win._mismatch_banner.isHidden()
        assert win._pid_field.text() == "0291880"
        assert win._name_field.text() == "王小明"
        assert win._nid_field.text() == "A123456789"
        assert win._birth_field.text() == "1975-05-06"
        assert win._hosp_field.text() == ""
        assert win._rad_combo.currentText() == "邱則誠醫師"
        assert len(win.all_finding_cards()) == 1
        assert "> Right breast: A 1.2 cm, oval, spiculated, high density mass" in win._report_edit.toPlainText()
        assert not win._remark_banner.isHidden()
        assert "病人左側曾開刀，請注意疤痕" in win._remark_banner._text_lbl.text()
        assert "病人左側曾開刀" not in win._report_edit.toPlainText()

        # 3) "另存 ODT" writes valid ODT without changing stats or uploading
        odt_out = tmp_path / "manual_save.odt"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(odt_out), "odt"))
        assert win.save_odt_as() == odt_out
        assert odt_out.is_file() and odt_out.stat().st_size > 10000
        assert store.get_today_and_session_counts("2026-12-15") == (0, 0)

        # 4) "儲存上傳並注入 RIS" with ANCHOR_NOT_FOUND prompt -> retries with replace_from_line1
        monkeypatch.setattr(win, "_prompt_anchor_not_found", lambda _d: "replace_from_line1")
        app.processEvents()
        assert win.finish_and_submit() is True
        assert len(copied) == 1
        assert len(uploaded) == 1 and uploaded[0]["odt_len"] > 10000
        assert len(inject_calls) == 2
        assert inject_calls[1]["mode"] == "replace_from_line1"
        assert inject_calls[1]["acc"] == "HX-260301197"
        assert inject_calls[1]["hash"] == "h123"
        assert "今日已儲存：1 人（本次：1 人）" in win._stats_btn.text()

        # The order can change while the report is open. Ignore cached eligibility.
        with monkeypatch.context() as local:
            local.setattr("app.ui_main_window.generate_odt_bytes",
                          lambda *_: pytest.fail("RIS-only report generated ODT"))
            for name in ("Mammography", "高風險乳房斷層攝影", ""):
                ris_state["orderName"] = name
                before = len(inject_calls)
                assert not win.finish_and_submit()
                assert len(inject_calls) == before
                assert win.finish_and_submit()
                assert len(inject_calls) > before and "BI-RADS 0" in inject_calls[-1]["text"]
                assert len(uploaded) == 1 and not win._save_odt_btn.isEnabled()
            assert not win._check_order(dict(ris_state, orderName="乳房攝影", accessionNo="OTHER"))
            assert not win._check_order(dict(ris_state, orderName="高風險", patientId="88888"))
            assert win._check_order(dict(ris_state, orderName="巡迴車"))

        # 5) Zero clipping check across Light/Dark + DPI matrix
        for avail, dpr, theme in (
            (QRect(0, 0, 1920, 1040), 1.0, "light"),
            (QRect(0, 0, 1280, 720), 1.5, "dark"),
        ):
            cfg["theme"] = theme
            win._apply_theme_and_scale(theme, dpr)
            win.position_and_show(avail_rect=avail, dpr_override=dpr)
            app.processEvents()
            assert avail.contains(win.geometry())
            assert win._header.geometry().right() <= win.width()
            assert win._footer.geometry().right() <= win.width()
            finish_br = win._finish_btn.mapTo(win, win._finish_btn.rect().bottomRight())
            assert finish_br.x() <= win.width() and finish_br.y() <= win.height()

            for card in win.all_finding_cards():
                for grp in card._groups.values():
                    host_w = grp._flow_host.width()
                    for btn in grp.buttons().values():
                        if not btn.isHidden():
                            assert btn.geometry().right() <= host_w + 1

        # 6) StatsDialog opens and displays counts, and clear_form hides remark banner
        dlg = StatsDialog(store, theme_name=cfg["theme"], parent=win)
        dlg.refresh_query()
        assert dlg._kpi_unique[1].text()
        dlg.close()

        ris_state["remark"] = ""
        win.clear_form()
        assert win._remark_banner.isHidden()
        ris_state["orderName"] = "乳房攝影"
        win.apply_ris_demographics(ris_state)
        win._assoc_checks[7].setChecked(True)
        from PySide6.QtTest import QTest
        for _ in range(100):
            if not win._prior_loading:
                break
            QTest.qWait(10)
        assert win.finish_and_submit() and len(uploaded) == 1
        assert "Associated findings" in inject_calls[-1]["text"]
    finally:
        win.close()
        app.processEvents()

def test_benign_dialog_sides_and_copy():
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app.ui_benign import BenignDialog

    app = _get_qapp()
    copied = []
    dlg = BenignDialog(writer=copied.append)
    dlg.show()
    app.processEvents()
    assert not dlg.copy_button.isEnabled()
    dlg.rows[0][0].click()
    dlg.rows[0][1].click()
    assert not dlg.rows[0][0].isChecked()
    dlg.rows[0][1].click()
    assert not dlg.copy_button.isEnabled()
    dlg.rows[1][2].click()
    dlg.rows[-1][1].click()
    QTest.keyClick(dlg.rows[-1][1], Qt.Key_Return)
    assert copied == [
        "> Diffuse punctate microcalcification in the bilateral breasts, benign finding is considered.\n"
        "> Coarse calcification in the left breast, benign finding is considered."
    ]
    assert not dlg.isVisible()
    dlg = BenignDialog("dark", writer=copied.append)
    assert not dlg.preview.toPlainText()
    dlg.show()
    dlg.rows[0][0].click()
    QTest.keyClick(dlg, Qt.Key_Escape)
    assert not dlg.isVisible() and len(copied) == 1


def test_benign_hotkey_dispatch(monkeypatch):
    import ctypes
    from app.benign_hotkey import BenignHotkey

    app = _get_qapp()
    received = []
    key = BenignHotkey(app, lambda: received.append(True))
    monkeypatch.setattr(ctypes.windll.user32, "RegisterHotKey", lambda *args: 0)
    assert not key.set_enabled(True)
    assert not key.registered
    monkeypatch.setattr(ctypes.windll.user32, "RegisterHotKey",
                        lambda *args: args == (None, key.HOTKEY_ID, 0x4002, ord("S")))
    monkeypatch.setattr(ctypes.windll.user32, "UnregisterHotKey", lambda *args: 1)
    assert key.set_enabled(True)
    try:
        thread = ctypes.windll.kernel32.GetCurrentThreadId()
        for code in (key.HOTKEY_ID + 1, key.HOTKEY_ID):
            assert ctypes.windll.user32.PostThreadMessageW(thread, key.WM_HOTKEY, code, 0)
        for _ in range(3):
            app.processEvents()
        assert received == [True]
    finally:
        key.close()
        app.removeNativeEventFilter(key)
    assert not key.registered


def test_screening_report_by_exam(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtTest import QTest
    from app.main import RightPcController
    from bridge import handoff_store as store, prior_sync as sync, prior_comparison as prior

    app = _get_qapp()
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    case = sync.Case.identify("0012345", "MG-000001", "2026-12-16")
    data = sync.Result("found", (
        sync.Prior("2023-01-01", "external", "image_only"),
        sync.Prior("2025-03-10", "internal", "reported", "4A"),
    ), surgery=("L",), masses=("RUO",))
    sync.publish(tmp_path, sync.Snapshot(case), data, assistant=sync.ASSISTANTS[0])
    store.record_side(tmp_path, case, "B", prior=1)  # what PACS showed for this examination
    assert not prior.lookup("12345", "MG-000001", case.exam).block
    assert not prior.lookup("0012345", "MG-000001", "2026-12-15").block
    assert prior.comparison_block(sync.Result("none")) == "> Comparison with previous study: No 無法取得舊片"
    assert prior.comparison_block(sync.Result("first")) == "> Comparison with previous study: No 第一次篩檢"
    assert prior.comparison_block(sync.Result("failed")) == "> Comparison with previous study: No 無法獲知是否有舊片"
    state = dict(ok=True, patientId="0012345", accessionNo="MG-000001", reportFound=True,
                 existingHash="abc", examDate=case.exam, doctorName=rp_config.DEFAULT_RADIOLOGIST,
                 verifiedOrder=dict(pid="0012345", acc="MG-000001", exam=case.exam, image=""))
    monkeypatch.setattr(mammo_ris_inject, "read_ris_state", lambda **kw: dict(state))
    monkeypatch.setattr(mammo_ris_inject, "read_ris_patient_demographics", lambda: dict(state))
    writes = []
    def inject(text, pid, **kw):
        writes.append((text, pid, kw))
        return mammo_ris_inject.InjectResult(True)
    monkeypatch.setattr(mammo_ris_inject, "inject_mammo_report", inject)
    ctrl = RightPcController.__new__(RightPcController)
    ctrl.config = dict(rp_config.DEFAULT_CONFIG, auto_clipboard=False)
    ctrl._benign_dialog = None
    ctrl.tray = SimpleNamespace(showMessage=lambda *args: None)
    ctrl._QMessageBox = SimpleNamespace(warning=lambda *args: None)
    ctrl.window = RightPcMainWindow(config_getter=lambda: ctrl.config, stats_store=StatsStore(tmp_path / "stats.db"))
    ctrl.window.position_and_show = lambda: None
    ctrl._open_benign()
    dlg = ctrl._benign_dialog
    for _ in range(100):
        QTest.qWait(10)
        if dlg.comparison is not None:
            break
    assert dlg.side.currentData() == "B"
    assert dlg.copy_button.isEnabled()
    dlg.side.setCurrentIndex(2)
    assert "> Comparison with previous study: Yes:\n>    2025/03/10 : BI-RADS category 4A\n>    2023/01/01 : 外院片\n> Breast density: C - The breast is " in dlg.preview.toPlainText()
    assert "right breast." in dlg.preview.toPlainText() and "BI-RADS Category 1" in dlg.preview.toPlainText()
    assert "手術" in dlg.prior_status.text() and "手術" not in dlg.preview.toPlainText()
    assert not dlg.rows[0][1].isEnabled()
    dlg.rows[0][0].click()
    assert "BI-RADS Category 2" in dlg.preview.toPlainText()
    dlg.side.setCurrentIndex(3)
    assert not dlg.copy_button.isEnabled()
    dlg.rows[0][0].click()
    assert "left breast." in dlg.preview.toPlainText()
    dlg.extra.setText("Example finding.")
    dlg.copy_button.click()
    assert len(writes) == 1 and writes[0][0].endswith("Conclusion:\n> ACR BI-RADS Category 2 - Benign. Suggest regular follow up.")
    assert writes[0][2] == dict(mode="mammo_replace", expected_accession="MG-000001", expected_existing_hash="abc",
                                verified_order=state["verifiedOrder"])
    ctrl._open_benign()
    dlg = ctrl._benign_dialog
    dlg.apply_prior(prior.Lookup("ok", "> Comparison: 首篩"))
    dlg.side.setCurrentIndex(1)
    assert "bilateral breasts." in dlg.preview.toPlainText()
    state["accessionNo"] = "MG-000002"
    dlg.copy_button.click()
    assert len(writes) == 1 and not dlg.isVisible()
    ctrl._open_benign()
    dlg = ctrl._benign_dialog
    payload = encode_payload([dict(type="arch", side="Lt")], pid_candidates=["0012345"])
    ctrl.window._read_ris_demographics = lambda: dict(state)
    ctrl._last_payload_key = ""
    ctrl._handle_serial_payload_ui("TEST", payload, {"done": threading.Event()})
    assert not dlg.isVisible() and "BI-RADS 0" in ctrl.window._report_edit.toPlainText()
    ctrl._open_benign()
    assert not ctrl._benign_dialog.isVisible() and len(writes) == 1
    ctrl.window._apply_prior(prior.Lookup("ok", "> Comparison: 首篩", "reference"))
    assert "> Comparison: 首篩\n" in ctrl.window._report_edit.toPlainText()
    assert "reference" not in ctrl.window._report_edit.toPlainText()
    ctrl.window.apply_ris_demographics(dict(state, accessionNo="MG-000003"))
    assert not ctrl.window.has_structured_report()
    ctrl.window.close()
    app.processEvents()


def test_physician_submission_asks_while_the_assistant_may_be_staging(tmp_path, monkeypatch):
    """H3: both ways of writing the formal report claim the case first; "No" writes nothing."""
    from types import SimpleNamespace
    from PySide6.QtTest import QTest
    from app.main import RightPcController
    from bridge import handoff_role, handoff_store as store, prior_sync as sync

    app = _get_qapp()
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(sync, "settings_path", lambda: tmp_path / "settings" / "prior-folder.json")
    monkeypatch.setattr(sync, "configured_folder", lambda: shared)
    handoff_role.set_role("doctor")
    case = sync.Case.identify("0012345", "MG-000001", "2026-12-16")
    pub = store.publish_draft(shared, case, prior_base=sync.Snapshot(case), draft_base=0, result=sync.Result("first"),
                              reference=store.Reference(), assistant=sync.ASSISTANTS[0])
    store.record_side(shared, case, "B", prior=1, draft=1)
    op = store.new_op()
    store.add_receipt(shared, case, 1, "staging", op, base=0)
    # The RIS row gives the PACS accession; the draft is under the one on the RIS screen.
    state = dict(ok=True, patientId="0012345", accessionNo="MG-000001001", orderAccession="MG-000001",
                 imageAccession="MG-000001001", examDate=case.exam, orderName="Mammography",
                 doctorName=rp_config.DEFAULT_RADIOLOGIST,
                 verifiedOrder=dict(pid="0012345", acc="MG-000001", exam=case.exam, image="MG-000001001"))
    writes, asked, answer = [], [], [QMessageBox.StandardButton.No]

    def inject(text, pid, **kw):
        writes.append(text)
        return mammo_ris_inject.InjectResult(True)

    monkeypatch.setattr(QMessageBox, "question", lambda _p, _t, text, *_a: asked.append(text) or answer[0])
    cfg = dict(rp_config.DEFAULT_CONFIG, auto_clipboard=False)
    win = RightPcMainWindow(config_getter=lambda: cfg, stats_store=StatsStore(tmp_path / "stats.db"),
                            ris_demographics_reader=lambda: dict(state), ris_injector=inject,
                            clipboard_writer=lambda _t: None)

    def wait(done):
        for _ in range(200):
            QTest.qWait(5)
            if done():
                return
        raise AssertionError("timeout")

    win.apply_ris_demographics(dict(state))
    wait(lambda: not win._prior_loading)
    assert win._current_prior_case == (case.key, case.exam, 1)
    win._assoc_checks[7].setChecked(True)
    assert not win.finish_and_submit()
    assert writes == [] and len(asked) == 1 and "待確認" in asked[0] and "已取消注入" in win._status_banner._text_lbl.text()
    assert store.latest(shared, "read", case).state == "reading"  # frozen although nothing was written

    # The other path: the screening dialog.
    monkeypatch.setattr(mammo_ris_inject, "read_ris_state", lambda **kw: dict(
        ok=True, patientId="0012345", accessionNo="MG-000001", reportFound=True, existingHash="abc"))
    monkeypatch.setattr(mammo_ris_inject, "read_ris_patient_demographics", lambda: dict(state))
    monkeypatch.setattr(mammo_ris_inject, "inject_mammo_report", inject)
    win.clear_form()
    ctrl = RightPcController.__new__(RightPcController)
    ctrl.config, ctrl.window, ctrl._benign_dialog = cfg, win, None
    ctrl.tray = SimpleNamespace(showMessage=lambda *args: None)
    ctrl._QMessageBox = SimpleNamespace(warning=lambda *args: None)
    ctrl._open_benign()
    dlg = ctrl._benign_dialog
    wait(lambda: dlg.comparison is not None)
    dlg.copy_button.click()
    assert writes == [] and len(asked) == 2 and dlg.isVisible()
    # The receipt came in: no question any more.
    store.add_receipt(shared, case, 1, "saved", op, base=1)
    dlg.copy_button.click()
    assert len(writes) == 1 and len(asked) == 2
    wait(lambda: store.latest(shared, "read", case).state == "sent")
    assert pub.case == case
    win.close()
    app.processEvents()


@pytest.mark.parametrize("name,eligible", [
    ("乳房攝影", True), ("高風險 (Mammography)", True), ("外展巡迴車", True),
    ("Mammography", False), ("mammography", False), ("乳房斷層攝影", False),
    ("乳房攝影 + 乳房斷層攝影", False), ("巡迴車 乳房斷層攝影", False),
    ("高風險乳房斷層攝影", False), ("", False), ("乳癌篩檢", False),
])
def test_odt_order_rules(name, eligible):
    assert rp_config.odt_eligible(name, True) is eligible
    assert not rp_config.odt_eligible(name, False)


@pytest.mark.parametrize("removed,expected,word", [
    (("R",), "L", "left breast"), (("L",), "R", "right breast"),
    ((), "B", "bilateral breasts"), (("L","R"), "", ""),
])
def test_assistant_mastectomy_all_reports(tmp_path, monkeypatch, removed, expected, word):
    from bridge import handoff_store as store, prior_sync as sync, prior_comparison as prior
    from app.ui_benign import ScreeningDialog
    app = _get_qapp()
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    ids = ("0012345", "MG-000001", "2026-12-16")
    sync.publish(tmp_path, sync.Snapshot(sync.Case.identify(*ids)),
                 sync.Result("first", surgery=("R",), mastectomy=removed), assistant=sync.ASSISTANTS[0])
    if expected == "B":  # no ticked mastectomy alone never means both breasts were imaged
        assert prior.lookup(*ids).imaged_side == "" and prior.SIDE_UNPROVEN in prior.lookup(*ids).message
        store.record_side(tmp_path, sync.Case.identify(*ids), "B", prior=1)
    result = prior.lookup(*ids)
    dlg = ScreeningDialog("light", "Test", lambda _: True)
    dlg.apply_prior(result)
    assert dlg.side.currentData() == expected
    if not expected:
        assert not dlg.copy_button.isEnabled() and not dlg.preview.toPlainText()
    else:
        assert f"are found in the {word}." in dlg.preview.toPlainText()
        assert dlg.preview.toPlainText().endswith("\n\nConclusion:\n> ACR BI-RADS Category 1 - Negative. Suggest regular follow up.")
        dlg.rows[0][{"R":0, "L":1, "B":2}[expected]].click()
        assert dlg.preview.toPlainText().endswith("\n\nConclusion:\n> ACR BI-RADS Category 2 - Benign. Suggest regular follow up.")
        assert "> No enlarged lymph nodes in the axilla." in dlg.preview.toPlainText()
        assert f"are found in the {word}." in dlg.preview.toPlainText()
        assert "手術" not in dlg.preview.toPlainText()
    report = generate_birads_report([dict(type="arch", side="Lt" if expected == "L" else "Rt")],
                                    {}, imaged_side=result.imaged_side)
    assert "BI-RADS 0" in report
    assert ("No suspicious mass lesion," in report) == (expected == "B")
    dlg.close()
    app.processEvents()


def test_benign_three_phrases_preview_and_submit():
    from app.ui_benign import ScreeningDialog
    from bridge.prior_comparison import Lookup
    app = _get_qapp()
    sent = []
    dlg = ScreeningDialog("light", "Test", lambda text: sent.append(text) or True, "自費乳房攝影")
    dlg.apply_prior(Lookup("ok", "> Comparison:\n>   2024-05-16  BI-RADS 2", imaged_side="B"))
    negative = dlg.preview.toPlainText()
    for row, col in enumerate((0, 2, 1)):
        dlg.rows[row][col].click()
    expected = (
        "Mammography of bilateral breasts on both craniocaudal and mediolateral oblique views was performed smoothly. It reveals:\n\n"
        "> technique: Full-Field Digital Mammography + digital breast tomosynthesis (3D)\n"
        "> Comparison:\n>   2024-05-16  BI-RADS 2\n"
        "> Breast density: C - The breasts are heterogeneously dense, which may obscure small masses.\n"
        "> Tissue loss, architectural distortion in the right breast, compatible with postoperative change.\n"
        "> Diffuse punctate microcalcification in the bilateral breasts, benign finding is considered.\n"
        "> Coarse calcification in the left breast, benign finding is considered.\n"
        "> No suspicious mass lesion, calcification, asymmetry and architectural distortion are found in the bilateral breasts.\n"
        "> No enlarged lymph nodes in the axilla.\n\n"
        "Conclusion:\n> ACR BI-RADS Category 2 - Benign. Suggest regular follow up."
    )
    assert dlg.preview.toPlainText() == expected
    for row, col in enumerate((0, 2, 1)):
        dlg.rows[row][col].click()
    assert dlg.preview.toPlainText() == negative
    for row, col in enumerate((0, 2, 1)):
        dlg.rows[row][col].click()
    dlg.copy_button.click()
    assert sent == [expected]
    app.processEvents()


@pytest.mark.parametrize("order,shown", [
    ("自費乳房攝影", "醫囑名稱　自費乳房攝影"),
    ("  高風險乳房攝影 ", "醫囑名稱　高風險乳房攝影"),
    ("", "醫囑名稱　未取得"),
])
def test_screening_dialog_shows_order_name(order, shown):
    from app.ui_benign import ScreeningDialog
    app = _get_qapp()
    dlg = ScreeningDialog("light", "Test", lambda text: True, order)
    assert dlg.order_label.text() == shown
    dlg.reject()
    app.processEvents()


@pytest.mark.parametrize("order,opening,technique", [
    ("高風險乳房攝影", "Screening mammography", "conventional 2D + digital breast tomosynthesis (3D) + synthesized 2D (s2D)"),
    ("乳房攝影", "Screening mammography", "Full-Field Digital Mammography"),
    ("巡迴車", "Screening mammography", "Full-Field Digital Mammography"),
    ("自費乳房斷層攝影", "Mammography", "Full-Field Digital Mammography + digital breast tomosynthesis (3D)"),
    ("MAMMOGRAPHY", "Diagnostic mammography", ""),
])
def test_shared_protocol(order, opening, technique, tmp_path):
    from app.ui_benign import ScreeningDialog
    from bridge.prior_comparison import Lookup
    app = _get_qapp()
    prior = Lookup("ok", "> Comparison with previous study: No 第一次篩檢", "", "L", ("R",))
    dlg = ScreeningDialog("light", "Test", lambda text: True, order)
    dlg.apply_prior(prior)
    win = RightPcMainWindow(config_getter=lambda: dict(rp_config.DEFAULT_CONFIG),
                            stats_store=StatsStore(tmp_path / "stats.db"))
    win._order_name = order
    win._apply_prior(prior)
    win.add_finding("arch", {"type":"arch", "side":"Lt"})
    for density in "cabd":
        dlg.density.set_current(density, emit=True)
        win._density.set_current(density, emit=True)
        text = dlg.preview.toPlainText()
        assert text.startswith(opening + " of left breast on both craniocaudal and mediolateral oblique views")
        if technique:
            assert "\n> technique: " + technique + "\n" in text
        else:
            assert "technique:" not in text.lower()
        assert "> S/p right mastectomy, which is not included in the current study." in text
        assert "\n" + density_line("L", density) + "\n" in text
        header = text.split("\n> No suspicious")[0]
        assert win._report_edit.toPlainText().startswith(header + "\n> Left breast:")
        dlg.rows[0][1].click()
        assert dlg.preview.toPlainText().startswith(header + "\n> Tissue loss")
        dlg.rows[0][1].click()
    win.clear_form()
    assert win._density.current() == "c"
    win.close()
    dlg.close()
    app.processEvents()


@pytest.mark.parametrize("side, chosen, verb", [
    ("B", "B", "breasts are"), ("L", "L", "breast is"), ("R", "R", "breast is"),
    ("L", "", "breast is"),  # a restored report keeps its sentence, not the side on screen
])
def test_density_can_be_changed_in_an_edited_report(side, chosen, verb, tmp_path):
    from app.report_generator import screening_report
    app = _get_qapp()
    win = RightPcMainWindow(config_getter=lambda: dict(rp_config.DEFAULT_CONFIG),
                            stats_store=StatsStore(tmp_path / "stats.db"))
    win._exam_side.setCurrentIndex(win._exam_side.findData(chosen))
    win._imaged_side = chosen
    comparison = "> Comparison with previous study: No 第一次篩檢"
    new = screening_report(side, "", comparison, order_name="乳房攝影").replace("Suggest", "Edited. Suggest")
    old = new.replace(density_line(side), "> Breast composition categories: c - the breast is heterogeneously "
                                          "dense, which may obscure small masses.")
    sentences = {
        "a": f"> Breast density: A - The {verb} almost entirely fatty.",
        "b": "> Breast density: B - There are scattered areas of fibroglandular density.",
        "c": f"> Breast density: C - The {verb} heterogeneously dense, which may obscure small masses.",
        "d": f"> Breast density: D - The {verb} extremely dense, which lowers the sensitivity of mammography.",
    }
    for start in (new, old):
        win._report_edit.setPlainText(start)
        assert win._report_manual_override
        for key in "dabc":
            win._density._buttons[key].click()
            assert win._report_edit.toPlainText() == new.replace(density_line(side), sentences[key])
    win._report_edit.setPlainText("> free text")
    win._density._buttons["a"].click()
    assert win._report_edit.toPlainText() == "> free text" and "沒有密度欄" in win._status_banner._text_lbl.text()
    win.close()
    app.processEvents()
