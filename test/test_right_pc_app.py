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
from app.report_generator import build_form_data, generate_birads_report, validate_all_findings
from app.stats_store import StatsStore
from app.ui_main_window import RightPcMainWindow
from app.ui_stats_dialog import StatsDialog
from app.ui_theme_color import DARK_COLOR_THEME, LIGHT_COLOR_THEME
from bridge import mammo_ris_inject
from workstation.schema import encode_payload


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
            "> Left breast: No abnormal mass, suspicious microcalcifications or architectural distortion are found.",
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
    assert "No abnormal mass, suspicious microcalcifications" not in multi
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
        "doctorName": "邱則誠",
        "techName": "林技師",
        "remark": "病人左側曾開刀，請注意疤痕",
        "demographicsComplete": True,
    }

    def fake_upload(api_url, odt_bytes, pinfo, findings, form_data, text_report, **_kw):
        uploaded.append({"url": api_url, "odt_len": len(odt_bytes), "pinfo": pinfo, "findings": findings})
        return {"ok": True}

    def fake_inject(text, pid, mode="mammo_replace", expected_accession=None, expected_existing_hash=None):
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
        assert win.finish_and_submit() is True
        assert len(copied) == 1
        assert len(uploaded) == 1 and uploaded[0]["odt_len"] > 10000
        assert len(inject_calls) == 2
        assert inject_calls[1]["mode"] == "replace_from_line1"
        assert inject_calls[1]["acc"] == "HX-260301197"
        assert inject_calls[1]["hash"] == "h123"
        assert "今日已儲存：1 人（本次：1 人）" in win._stats_btn.text()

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
    finally:
        win.close()
        app.processEvents()
