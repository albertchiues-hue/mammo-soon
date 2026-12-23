"""Synthetic verification suite for 助理備稿與醫師判讀協作設計.

Covers all items in docs/superpowers/specs/2026-12-16-ris-assistant-handoff-design.md:
- 同人多單, 前導零與大小寫保留, 不同日期
- 換人途中晚到回覆 (ComparisonLoader & ris_follow.Follower)
- 空欄, 未查與查無, 斷線, 重匯, 版本衝突, 重複點擊, 部分成功
- 醫師修改 (異常報告 RightPcMainWindow & 篩檢 ScreeningDialog)
- 輸出隔離 (OP site / 手術史 / 腫塊 / 備註絕不進入正式報告、ODT、上傳、剪貼簿或通知)
- 角色分離、醫師協作清單 (HandoffBoardDialog) 與獨立助理備稿視窗 (AssistantHandoffWindow)
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app import config as rp_config
from app import handoff_progress
from app.comparison_loader import ComparisonLoader
from app.report_generator import comparison_from_report, replace_comparison_in_report
from app.stats_store import StatsStore
from app.ui_assistant_handoff import AssistantHandoffWindow
from app.ui_benign import ScreeningDialog
from app.ui_comparison import ComparisonDialog
from app.ui_handoff_board import HandoffBoardDialog
from app.ui_main_window import RightPcMainWindow
from bridge import (
    assistant_session as session_mod,
    handoff_pipeline as pipeline,
    handoff_role,
    handoff_status as status,
    handoff_store as store,
    mammo_ris_inject,
    prior_comparison as prior,
    prior_review as review,
    prior_sync as sync,
    ris_follow,
)


def _qapp():
    return QApplication.instance() or QApplication([])


def _setup_env(tmp_path: Path, monkeypatch, role: str = "assistant"):
    shared = tmp_path / "shared"
    shared.mkdir(exist_ok=True)
    local = tmp_path / "local"
    local.mkdir(exist_ok=True)
    settings = tmp_path / "settings" / "prior-sync.txt"
    monkeypatch.setattr(sync, "settings_path", lambda: settings)
    monkeypatch.setattr(sync, "configured_folder", lambda: shared)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    if role:
        handoff_role.set_role(role)
    return shared, local


def _row_reply(pid: str, acc: str, exam: str, *, row_pid=None, row_acc=None,
               visible_pid=None, visible_acc=None, ok=True, panel=True, row=True,
               extra=None) -> dict:
    d = {
        "ok": ok,
        "panelFound": panel,
        "rowFound": row,
        "visiblePatientId": pid if visible_pid is None else visible_pid,
        "visibleAccessionNo": acc if visible_acc is None else visible_acc,
        "patientId": pid if row_pid is None else row_pid,
        "accessionNo": acc if row_acc is None else row_acc,
        "examDate": exam,
        "rowMatchesVisible": True,  # intentionally True to prove ris_follow does not trust it
    }
    if extra:
        d.update(extra)
    return d


# 1. 同人多單、前導零、大小寫保留、不同日期、空欄
def test_ris_follow_strict_identity_leading_zeros_case_and_blank():
    # Leading zeros preserved; dropping zeros must fail even when rowMatchesVisible=True
    bad_zero = ris_follow.verify(_row_reply("0012345", "MG001", "2026-12-19", row_pid="12345"))
    assert not bad_zero.ok and bad_zero.error == "PID_MISMATCH"

    # Letter case preserved
    bad_case = ris_follow.verify(_row_reply("0012345", "Ab1234", "2026-12-19", row_acc="ab1234"))
    assert not bad_case.ok and bad_case.error == "ACC_MISMATCH"

    # Exact screen + PACS 001 suffix accepted
    good_pacs = ris_follow.verify(_row_reply("0012345", "Ab1234", "2026-12-19", row_acc="Ab1234001"))
    assert good_pacs.ok and good_pacs.target.pid == "0012345" and good_pacs.target.acc == "Ab1234"

    # Blank fields rejected
    for kw in ({"visible_pid": ""}, {"visible_acc": ""}, {"row_pid": ""}, {"exam": ""}):
        exam = kw.pop("exam", "2026-12-19")
        res = ris_follow.verify(_row_reply("0012345", "Ab1234", exam, **kw))
        assert not res.ok and res.error == "INCOMPLETE"

    # Trailing whitespace rejected
    ws = ris_follow.verify(_row_reply("0012345", "Ab1234", "2026-12-19", visible_pid="0012345 "))
    assert not ws.ok and ws.error == "UNCLEAR"


def test_same_patient_multiple_orders_and_different_dates(tmp_path, monkeypatch):
    shared, _ = _setup_env(tmp_path, monkeypatch, role="assistant")
    c1 = sync.Case.identify("0012345", "MG-001", "2026-12-19")
    c2 = sync.Case.identify("0012345", "MG-002", "2026-12-19")
    c3 = sync.Case.identify("0012345", "MG-001", "2026-12-18")
    assert c1.key != c2.key and c1.key == c3.key and c1.exam != c3.exam

    r1 = sync.Result("found", (sync.Prior("2025-01-10", "internal", "reported", "2"),))
    r2 = sync.Result("first")
    store.publish_draft(shared, c1, prior_base=sync.Snapshot(c1), draft_base=0, result=r1,
                        reference=store.Reference(op_site="Rt UOQ"), assistant=sync.ASSISTANTS[0])
    store.publish_draft(shared, c2, prior_base=sync.Snapshot(c2), draft_base=0, result=r2,
                        reference=store.Reference(), assistant=sync.ASSISTANTS[0])

    # Lookup isolates by exact (pid, acc, exam)
    l1 = prior.lookup("0012345", "MG-001", "2026-12-19")
    l2 = prior.lookup("0012345", "MG-002", "2026-12-19")
    l3 = prior.lookup("0012345", "MG-001", "2026-12-18")
    l_nozero = prior.lookup("12345", "MG-001", "2026-12-19")

    assert l1.ready and "2025/01/10" in l1.block and "OP site：Rt UOQ" in l1.reference
    assert l2.ready and "第一次篩檢" in l2.block
    assert not l3.ready and not l3.block
    assert not l_nozero.ready and not l_nozero.block

    # Shared filenames & file contents must never contain raw patient ID or accession
    for path in shared.iterdir():
        assert "0012345" not in path.name and "MG-001" not in path.name
        raw = path.read_text(encoding="utf-8")
        assert "0012345" not in raw and "MG-001" not in raw


# 2. 換人途中晚到回覆 (ComparisonLoader & Poller)
def test_comparison_loader_drops_late_reply_on_case_switch():
    _qapp()
    gate_a = threading.Event()
    delivered = []

    def slow_lookup(pid, acc, exam):
        case_key = sync.Case.identify(pid, acc, exam).key
        if acc == "ACC-A":
            gate_a.wait(timeout=2.0)
            return prior.Lookup("case A", "> Comparison A", case_key=case_key, draft_revision=1, ready=True)
        return prior.Lookup("case B", "> Comparison B", case_key=case_key, draft_revision=1, ready=True)

    loader = ComparisonLoader(None, delivered.append, lookup=slow_lookup)
    loader.load("0011111", "ACC-A", "2026-12-19")
    loader.load("0022222", "ACC-B", "2026-12-19")
    for _ in range(50):
        QTest.qWait(10)
        if delivered:
            break
    gate_a.set()
    QTest.qWait(60)
    assert len(delivered) == 1
    assert delivered[0].message == "case B"


def test_poller_single_inflight_two_identical_and_late_drop():
    delivered = []
    calls = []
    replies = [
        _row_reply("0011111", "ACC-1", "2026-12-19"),
        _row_reply("0011111", "ACC-1", "2026-12-19"),
        _row_reply("0022222", "ACC-2", "2026-12-19"),
        _row_reply("0022222", "ACC-2", "2026-12-19"),
    ]
    idx = {"i": 0}
    pending_jobs = []

    def read_fn():
        i = idx["i"]
        idx["i"] += 1
        calls.append(i)
        return replies[i]

    poller = ris_follow.Follower(read_fn, delivered.append, run=pending_jobs.append, post=lambda fn: fn())
    assert poller.tick() is True
    assert poller.tick() is False  # one in flight
    pending_jobs.pop(0)()
    assert delivered == []  # only 1 reading so far

    assert poller.tick() is True
    pending_jobs.pop(0)()
    assert len(delivered) == 1 and delivered[0].target.acc == "ACC-1"

    # Start read for ACC-2, then reset before it returns -> late reply must be dropped
    assert poller.tick() is True
    late_job = pending_jobs.pop(0)
    poller.reset()
    late_job()
    assert len(delivered) == 1


# 3. 未查、查無、查詢失敗、斷線、換單未存保護、版本衝突
def test_assistant_session_unqueried_failed_offline_conflict_and_switch(tmp_path, monkeypatch):
    shared, local = _setup_env(tmp_path, monkeypatch, role="assistant")
    failed_rec = review.Record("0012345", "MG-FAIL", "2026-12-19", "failed", reason="PACS 逾時")
    sess = session_mod.AssistantSession(lambda: shared, lambda: [failed_rec], local=local)

    # Unqueried case -> opens blank manual draft marked 尚未查詢, cannot complete yet
    t_unq = ris_follow.Target("0099999", "MG-UNQ", "2026-12-19")
    sess.on_reading(ris_follow.Reading(True, t_unq))
    assert sess.work is not None and sess.work.unqueried
    assert session_mod.UNQUERIED in sess.message
    assert "尚未查詢" in sess.blocked()

    # Assistant checks and marks 無舊片 -> now completable without fake date/grade
    sess.set_state("none")
    sess.set_reference(op_site="Lt LOQ", note="check scar")
    assert sess.blocked() == ""

    # RIS moves to another case while dirty -> edits stay on original case, completing blocked
    t_fail = ris_follow.Target("0012345", "MG-FAIL", "2026-12-19")
    sess.on_reading(ris_follow.Reading(True, t_fail))
    assert sess.pending == t_fail
    assert sess.work.target == t_unq
    assert "RIS 已換到其他檢單" in sess.blocked()

    # Save locally -> switches to pending case (which is query-failed, so also blocked until reviewed)
    sess.save_local()
    assert sess.work.target == t_fail
    assert "查詢失敗" in sess.blocked()

    # Return to t_unq -> local saved edits restored
    sess.on_reading(ris_follow.Reading(True, t_unq))
    assert sess.work.target == t_unq and sess.work.reference.op_site == "Lt LOQ"

    # Offline -> editing allowed, RIS staging strictly refused
    sess.on_reading(ris_follow.Reading(False, error="BRIDGE_NOT_RUNNING", message="離線", offline=True))
    assert sess.online is False
    assert sess.stage().state == "refused"

    # Back online -> simulate concurrent publish causing version conflict
    sess.on_reading(ris_follow.Reading(True, t_unq))
    store.publish_draft(shared, t_unq.case, prior_base=sync.Snapshot(t_unq.case), draft_base=0,
                        result=sync.Result("first"), reference=store.Reference(), assistant=sync.ASSISTANTS[0])
    with pytest.raises(sync.Conflict):
        sess.complete(sync.ASSISTANTS[0])
    assert "版本衝突" in sess.message
    # The edits stay on screen, but only an explicit decision puts them over the other version.
    with pytest.raises(ValueError):
        sess.complete(sync.ASSISTANTS[0])
    assert store.read_draft(shared, t_unq.case).draft.revision == 1
    sess.keep_edits()
    pub = sess.complete(sync.ASSISTANTS[0])
    assert pub.draft.revision == 2
    # comparison_text never includes reference fields
    comp_txt = sess.comparison_text()
    assert "無法取得舊片" in comp_txt
    assert "Lt LOQ" not in comp_txt and "check scar" not in comp_txt


# 4. 重複點擊、部分成功、自動暫存預設關閉 (RIS 待人工暫存)
def test_pipeline_single_write_partial_success_and_manual_default(tmp_path, monkeypatch):
    shared, _ = _setup_env(tmp_path, monkeypatch, role="assistant")
    target = ris_follow.Target("0012345", "MG-100", "2026-12-19")
    prepared = pipeline.prepare(target, sync.Result("first"), store.Reference(op_site="Rt"))
    pub = pipeline.publish(shared, prepared, prior_base=sync.Snapshot(target.case),
                           draft_base=0, assistant=sync.ASSISTANTS[0])

    # Default AgentPort is read-only (can_stage=False) -> manual temp-save
    assert pipeline.AgentPort.can_stage is False
    default_out = pipeline.verify_and_stage(shared, pub, target, None, auto=False)
    assert default_out.state == "manual" and "人工" in default_out.message

    # Fake port returning timeout/unknown -> marked unknown, automatic retry strictly refused
    class _TimeoutPort:
        can_stage = True
        def read_row(self):
            return _row_reply(target.pid, target.acc, target.exam, extra={
                "rawAccessNo": target.acc, "orderName": "乳房攝影", "orderNames": ["乳房攝影"]})
        def stage_once(self, _order):
            return pipeline.StageAnswer("ambiguous", "NO_RECEIPT")

    out1 = pipeline.verify_and_stage(shared, pub, target, _TimeoutPort(), auto=True, imaged="B")
    assert out1.state == "unknown"
    out2 = pipeline.verify_and_stage(shared, pub, target, _TimeoutPort(), auto=True, retry=True)
    assert out2.state == "refused" and "不自動重試" in out2.message

    # Even with RIS unknown/failed, physician can still read the published shared draft (partial success)
    lk = prior.lookup(target.pid, target.acc, target.exam)
    assert lk.ready and "第一次篩檢" in lk.block


# 5. 重匯、狀態表、醫師協作清單 (HandoffBoardDialog) 與角色分離
def test_reimport_and_handoff_board_filters_local_map_and_manual_done(tmp_path, monkeypatch):
    _qapp()
    shared, _ = _setup_env(tmp_path, monkeypatch, role="doctor")
    day = "2026-12-19"
    c1 = sync.Case.identify("0012345", "MG-A1", day)
    c2 = sync.Case.identify("0012346", "MG-A2", day)
    c3 = sync.Case.identify("0012347", "MG-A3", day)

    # Before import -> 尚未匯入名單
    b0 = status.board(shared, day)
    assert b0.imported is False

    # First import: c1, c2
    wl1 = store.publish_list(shared, day, [c1, c2])
    assert [e.seq for e in wl1.entries] == [1, 2]
    # Publish draft for c1
    pub1 = store.publish_draft(shared, c1, prior_base=sync.Snapshot(c1), draft_base=0,
                               result=sync.Result("first"), reference=store.Reference(), assistant=sync.ASSISTANTS[0])

    # Re-import with overlap (c2) and new (c3) -> merges, preserves seq/batch & published drafts
    wl2 = store.publish_list(shared, day, [c2, c3])
    assert [(e.key, e.seq, e.batch) for e in wl2.entries] == [(c1.key, 1, 1), (c2.key, 2, 1), (c3.key, 3, 2)]

    # Notification contains counts ONLY, never any identifier
    note = status.notification(frozenset(), frozenset({c1.key}))
    assert "新備妥 1 筆" in note
    assert "0012345" not in note and "MG-A1" not in note and c1.key not in note

    # Open HandoffBoardDialog
    dlg = HandoffBoardDialog(folder_getter=lambda: shared)
    dlg.day_edit.setText(day)
    dlg.refresh_now()
    # Default filter is 可判讀 -> only c1
    assert dlg.table.rowCount() == 1
    assert dlg.table.item(0, 3).text() == "已備妥／RIS 待人工暫存"
    # Without local map, accession column is blank (never guessed)
    assert dlg.table.item(0, 4).text() == ""

    # Supply local map for c1 only -> shows MG-A1 for c1, blank for others
    dlg.set_local_map({c1.key: ("0012345", "MG-A1")})
    assert dlg.table.item(0, 4).text() == "MG-A1"

    # Switch to 全部 -> all 3 orders
    dlg.set_filter("全部")
    assert dlg.table.rowCount() == 3
    assert dlg.table.item(1, 4).text() == ""  # c2 not in local map -> blank

    # Doctor marks c1 as 人工確認完成 -> moves to 已完成, excluded from 未完成
    dlg.table.selectRow(0)
    assert dlg.manual_done_btn.isEnabled()
    assert dlg.mark_selected_done_manual() is True
    dlg.set_filter("未完成")
    assert dlg.table.rowCount() == 2
    dlg.set_filter("全部")
    assert dlg.table.item(0, 3).text() == "人工確認完成"
    # Progress must never regress back to reading
    prog = handoff_progress.record(c1, pub1.draft.revision, "reading", folder=shared)
    assert prog.state == "done_manual"

    # Offline error marks stale while keeping last known board
    dlg.apply_update(None, "12:00:00", "模擬斷線")
    assert "斷線：資料可能過期" in dlg.sync_label.text()
    dlg.close()


# 6. 異常報告 (RightPcMainWindow) 接受助理備稿、醫師修改、不重覆帶入、ODT/預覽/RIS 同步、輸出隔離
def test_abnormal_report_accepts_draft_syncs_odt_and_isolates_reference(tmp_path, monkeypatch):
    _qapp()
    shared, _ = _setup_env(tmp_path, monkeypatch, role="doctor")
    case = sync.Case.identify("0012345", "MG-AB01", "2026-12-19")
    res = sync.Result("found", (
        sync.Prior("2024-05-01", "internal", "reported", "2"),
        sync.Prior("2023-02-15", "internal", "image_only"),
    ), surgery=("R",), masses=("RUO",))
    ref = store.Reference(op_site="Rt UOQ", surgery="excision 2022", mass="Rt 2cm", note="secret_ref_note")
    pub1 = store.publish_draft(shared, case, prior_base=sync.Snapshot(case), draft_base=0,
                               result=res, reference=ref, assistant=sync.ASSISTANTS[0])

    captured_clip = []
    captured_upload = []
    captured_ris = []

    def fake_upload(api_url, odt_bytes, pinfo, findings, form_data, report_txt):
        captured_upload.append((odt_bytes, report_txt, form_data))
        return {"ok": True}

    def fake_inject(text, pid, **kw):
        captured_ris.append((text, pid, kw))
        return mammo_ris_inject.InjectResult(True)

    demo = {
        "ok": True, "patientId": "0012345", "accessionNo": "MG-AB01", "examDate": "2026-12-19",
        "verifiedOrder": {"pid": "0012345", "acc": "MG-AB01", "exam": "2026-12-19", "image": ""},
        "patientName": "TEST", "nationalId": "A123456789", "birthDate": "1970-01-01",
        "orderName": "乳房攝影", "doctorName": rp_config.DEFAULT_RADIOLOGIST, "demographicsComplete": True,
    }
    cfg = dict(rp_config.DEFAULT_CONFIG, auto_ris_inject=True)
    win = RightPcMainWindow(
        config_getter=lambda: cfg,
        stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(demo),
        ris_injector=fake_inject,
        report_uploader=fake_upload,
        clipboard_writer=captured_clip.append,
    )
    # Run handoff progress synchronously for deterministic testing
    win._handoff_recorder = handoff_progress.Recorder(run=lambda fn: fn())

    win.apply_ris_demographics(demo)
    win.add_finding("mass", {"type": "mass", "side": "Rt", "quadrant": "UOQ", "depth": "middle third",
                             "distance": "3.0", "shape": "irregular", "margin": "spiculated", "density": "high density", "size": "1.5"})
    lk1 = prior.lookup("0012345", "MG-AB01", "2026-12-19")
    win._apply_prior(lk1)

    report_txt = win._report_edit.toPlainText()
    assert "> Comparison with previous study: Yes:" in report_txt
    assert ">    2024/05/01 : BI-RADS category 2" in report_txt
    assert ">    2023/02/15" in report_txt
    assert "畫面參考（不寫入報告）" in win._prior_note.text()
    assert "secret_ref_note" in win._prior_note.text()

    # Doctor progress recorded as reading
    assert store.latest(shared, "read", case).state == "reading"

    # Re-applying the exact same published version skips (no prompt, no overwrite)
    asked = []
    win._confirm_apply_prior = lambda r: (asked.append(r), False)[1]
    win._apply_prior(lk1)
    assert asked == []

    # Publish v2 -> prompts doctor; declining keeps current text
    pub2 = store.publish_draft(shared, case, prior_base=pub1.prior, draft_base=pub1.draft.revision,
                               result=sync.Result("first"), reference=ref, assistant=sync.ASSISTANTS[0])
    lk2 = prior.lookup("0012345", "MG-AB01", "2026-12-19")
    win._apply_prior(lk2)
    assert len(asked) == 1
    assert "2024/05/01" in win._report_edit.toPlainText()

    # Doctor edits comparison manually via replace_comparison_in_report -> keeps BI-RADS Category 0
    before_grade = [l for l in win._report_edit.toPlainText().splitlines() if "BI-RADS" in l and "Category" in l]
    win._comparison = "> Comparison with previous study: Yes:\n>    2025/06/01 : BI-RADS category 3"
    win._report_manual_override = True
    win._apply_comparison_to_editor()
    after_txt = win._report_edit.toPlainText()
    assert "2025/06/01 : BI-RADS category 3" in after_txt
    assert [l for l in after_txt.splitlines() if "BI-RADS" in l and "Category" in l] == before_grade

    # Finish & export -> preview, ODT content.xml, upload, RIS, and clipboard all have comparison
    # and NONE contain any reference field (OP site / surgery / mass / note)!
    assert win.finish_and_submit() is True
    assert len(captured_upload) == 1 and len(captured_ris) == 1 and len(captured_clip) == 1
    odt_bytes, uploaded_txt, _ = captured_upload[0]
    with zipfile.ZipFile(tmp_path / "out.odt", "w") as _:
        pass
    (tmp_path / "out.odt").write_bytes(odt_bytes)
    with zipfile.ZipFile(tmp_path / "out.odt", "r") as zf:
        odt_xml = zf.read("content.xml").decode("utf-8")

    for target_text in (uploaded_txt, captured_ris[0][0], captured_clip[0], odt_xml):
        assert "2025/06/01 : BI-RADS category 3" in target_text
        for forbidden in ("secret_ref_note", "excision 2022", "Rt 2cm", "OP site"):
            assert forbidden not in target_text

    # Doctor progress recorded as sent (remains in unfinished list: 已送入／待確認)
    assert store.latest(shared, "read", case).state == "sent"
    win.close()


# 7. ComparisonDialog 驗證 + ScreeningDialog 輸出隔離 + AssistantHandoffWindow UI
def test_comparison_dialog_and_assistant_window_ui(tmp_path, monkeypatch):
    _qapp()
    shared, local = _setup_env(tmp_path, monkeypatch, role="assistant")

    # ComparisonDialog sorts newest first, preserves blank grade, rejects duplicate dates
    dlg = ComparisonDialog("found", (("2023/01/01", ""), ("2025/03/10", "BI-RADS category 2")))
    dlg.accept()
    assert dlg.state == "found" and dlg.rows == (("2025/03/10", "BI-RADS category 2"), ("2023/01/01", ""))
    assert ">    2025/03/10 : BI-RADS category 2" in dlg.block()
    assert ">    2023/01/01" in dlg.block()
    dlg.close()

    # ScreeningDialog reference isolation
    sdlg = ScreeningDialog("light", "病歷號 0012345", lambda _t: True, order_name="乳房攝影", exam_date="2026-12-19")
    sdlg._handoff_recorder = handoff_progress.Recorder(run=lambda fn: fn())
    lk = prior.Lookup(
        "已帶入助理備稿（第 1 版）",
        "> Comparison with previous study: No 第一次篩檢",
        "OP site：Lt UIQ　備註：only_screen_ref",
        "B",
        (),
        sync.Case.identify("0012345", "MG-S1", "2026-12-19").key,
        1, 1, "first", (), True,
    )
    sdlg.apply_prior(lk)
    assert "only_screen_ref" in sdlg.prior_reference.text()
    assert "only_screen_ref" not in sdlg.preview.toPlainText()
    assert "第一次篩檢" in sdlg.preview.toPlainText()
    sdlg.close()

    # AssistantHandoffWindow follows RIS, blocks complete on pending switch, copies comparison only
    copied = []
    awin = AssistantHandoffWindow(
        shared=lambda: shared,
        records=lambda: [],
        read_row=lambda: _row_reply("0055555", "MG-AW1", "2026-12-19"),
        local=local,
        clipboard_writer=copied.append,
        auto_poll=False,
    )
    awin._on_stable_reading(ris_follow.Reading(True, ris_follow.Target("0055555", "MG-AW1", "2026-12-19")))
    assert "尚未查詢" in awin.case_label.text()
    assert not awin.btn_complete.isEnabled()

    awin._set_state("first")
    awin.ref_edits["op_site"].setText("Rt C")
    awin.ref_edits["note"].setText("ref_only_note")
    awin._sync_reference_from_ui()
    assert awin.btn_complete.isEnabled()

    awin._complete()
    assert awin.session.published is not None
    assert "RIS 待人工暫存" in awin.ris_mode_label.text()

    awin._copy_comparison()
    assert len(copied) == 1 and "第一次篩檢" in copied[0]
    assert "Rt C" not in copied[0] and "ref_only_note" not in copied[0]
    awin.close()


# 8. 異常報告走實際 RIS 同步 + ComparisonLoader + 左機工作站 payload，備稿比較段進入報告
def test_abnormal_report_receives_draft_through_loader_and_workstation_payload(tmp_path, monkeypatch):
    from workstation.schema import encode_payload

    _qapp()
    shared, _ = _setup_env(tmp_path, monkeypatch, role="doctor")
    case = sync.Case.identify("0012345", "MG-AB02", "2026-12-19")
    res = sync.Result("found", (sync.Prior("2024-05-01", "internal", "reported", "2"),), masses=("RUO",))
    ref = store.Reference(op_site="Rt UOQ", note="secret_ref_note")
    store.publish_draft(shared, case, prior_base=sync.Snapshot(case), draft_base=0,
                        result=res, reference=ref, assistant=sync.ASSISTANTS[0])
    demo = {"ok": True, "patientId": "0012345", "accessionNo": "MG-AB02", "examDate": "2026-12-19",
            "orderName": "乳房攝影", "doctorName": rp_config.DEFAULT_RADIOLOGIST, "demographicsComplete": True}
    win = RightPcMainWindow(
        config_getter=lambda: dict(rp_config.DEFAULT_CONFIG),
        stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(demo),
        clipboard_writer=lambda _t: None,
    )
    win._handoff_recorder = handoff_progress.Recorder(run=lambda fn: fn())
    payload = encode_payload([{"type": "mass", "side": "Rt", "quadrant": "UOQ", "depth": "middle third",
                               "distance": "3.0", "shape": "irregular", "margin": "spiculated",
                               "density": "high density", "size": "1.5"}],
                             study_date="2026-12-19", pid_candidates=["0012345"])

    # Payload first: the lookup is still running in the background when findings arrive
    assert win.apply_workstation_payload(payload, sync_ris=True) is True
    for _ in range(150):
        if not win._prior_loading:
            break
        QTest.qWait(20)
    assert not win._prior_loading
    text = win._report_edit.toPlainText()
    assert ">    2024/05/01 : BI-RADS category 2" in text
    assert "secret_ref_note" not in text and "Rt UOQ" not in text
    assert "secret_ref_note" in win._prior_note.text()
    assert store.latest(shared, "read", case).state == "reading"

    # The same version read again on the next RIS sync is not applied twice nor prompted
    win._confirm_apply_prior = lambda _r: pytest.fail("same version must not prompt")
    assert win.apply_workstation_payload(payload, sync_ris=True) is True
    for _ in range(150):
        if not win._prior_loading:
            break
        QTest.qWait(20)
    assert win._report_edit.toPlainText().count("> Comparison with previous study") == 1
    win.close()


# 9. 篩檢對話框：醫師先勾良性片語、備稿才到 -> 直接帶入比較段，不覆蓋片語、不卡住預覽
def test_screening_draft_arriving_after_phrases_is_applied(tmp_path, monkeypatch):
    _qapp()
    _setup_env(tmp_path, monkeypatch, role="doctor")
    dlg = ScreeningDialog("light", "病歷號 0012345", lambda _t: True, order_name="乳房攝影", exam_date="2026-12-19")
    dlg._handoff_recorder = handoff_progress.Recorder(run=lambda fn: None)
    dlg.side.setCurrentIndex(dlg.side.findData("B"))
    dlg.rows[0][0].setChecked(True)
    dlg.extra.setText("extra line")
    picked = dlg.phrases()
    assert picked
    dlg._confirm_apply_prior = lambda _r: pytest.fail("phrases alone must not prompt")
    lk = prior.Lookup(
        "已帶入助理備稿（第 1 版）",
        "> Comparison with previous study: Yes:\n>    2024/05/01 : BI-RADS category 2",
        "備註：screen_only", "B", (), sync.Case.identify("0012345", "MG-S2", "2026-12-19").key,
        1, 1, "found", (("2024/05/01", "BI-RADS category 2"),), True,
    )
    dlg.apply_prior(lk)
    preview = dlg.preview.toPlainText()
    assert ">    2024/05/01 : BI-RADS category 2" in preview
    assert all(line in preview for line in picked) and "extra line" in preview
    assert "screen_only" not in preview
    assert dlg.copy_button.isEnabled()

    # After the physician edits the comparison, a newer draft is offered, never forced
    dlg.comparison_edited = True
    asked = []
    dlg._confirm_apply_prior = lambda r: (asked.append(r), False)[1]
    lk2 = prior.Lookup(lk.message, "> Comparison with previous study: No 第一次篩檢", "", "B", (),
                       lk.case_key, 2, 2, "first", (), True)
    dlg.apply_prior(lk2)
    assert len(asked) == 1 and "2024/05/01" in dlg.preview.toPlainText()
    dlg.close()


def _wait_prior(win):
    for _ in range(150):
        if not win._prior_loading:
            break
        QTest.qWait(20)
    QTest.qWait(20)
    assert not win._prior_loading


_MASS = {"type": "mass", "side": "Rt", "quadrant": "UOQ", "depth": "middle third", "distance": "3.0",
         "shape": "irregular", "margin": "spiculated", "density": "high density", "size": "1.5"}


# 10. 左機 OCR 日期與 RIS 日期不一致：同一病人同一檢查單，不可清掉備稿與比較段
def test_exam_date_mismatch_keeps_assistant_draft(tmp_path, monkeypatch):
    from workstation.schema import encode_payload

    _qapp()
    shared, _ = _setup_env(tmp_path, monkeypatch, role="doctor")
    case = sync.Case.identify("0012345", "MG-DT01", "2026-12-19")
    res = sync.Result("found", (sync.Prior("2024-05-01", "internal", "reported", "2"),), masses=("RUO",))
    ref = store.Reference(op_site="Rt UOQ", surgery="excision 2022", mass="Rt 2cm", note="secret_ref_note")
    store.publish_draft(shared, case, prior_base=sync.Snapshot(case), draft_base=0,
                        result=res, reference=ref, assistant=sync.ASSISTANTS[0])
    demo = {"ok": True, "patientId": "0012345", "accessionNo": "MG-DT01", "examDate": "2026-12-19",
            "verifiedOrder": {"pid": "0012345", "acc": "MG-DT01", "exam": "2026-12-19", "image": ""},
            "patientName": "TEST", "nationalId": "A123456789", "birthDate": "1970-01-01",
            "orderName": "乳房攝影", "doctorName": rp_config.DEFAULT_RADIOLOGIST, "demographicsComplete": True}
    uploads, ris_writes, clips = [], [], []
    win = RightPcMainWindow(
        config_getter=lambda: dict(rp_config.DEFAULT_CONFIG, auto_ris_inject=True),
        stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(demo),
        ris_injector=lambda text, pid, **kw: (ris_writes.append(text), mammo_ris_inject.InjectResult(True))[1],
        report_uploader=lambda _u, odt, *_a: (uploads.append(odt), {"ok": True})[1],
        clipboard_writer=clips.append,
    )
    win._handoff_recorder = handoff_progress.Recorder(run=lambda fn: fn())
    win._confirm_apply_prior = lambda _r: pytest.fail("same draft must not prompt")

    # Draft arrives through the real RIS sync + ComparisonLoader.
    win.apply_ris_demographics(demo)
    _wait_prior(win)
    comparison = win._comparison
    assert "2024/05/01 : BI-RADS category 2" in comparison
    applied = win._applied_prior

    # Left workstation OCR gives a different study date for the same patient and accession.
    payload = encode_payload([_MASS], study_date="2026-12-18", pid_candidates=["0012345"])
    assert win.apply_workstation_payload(payload, sync_ris=False) is True
    assert win._exam_date_field.text() == "2026-12-18"
    assert win._comparison == comparison and win._applied_prior == applied
    assert win._comparison_state == "found" and win._comparison_rows
    assert "secret_ref_note" in win._prior_note.text()
    assert ">    2024/05/01 : BI-RADS category 2" in win._report_edit.toPlainText()

    # Typing another date by hand does not clear it either.
    win._exam_date_field.setText("2026-12-17")
    assert win._comparison == comparison
    assert ">    2024/05/01 : BI-RADS category 2" in win._report_edit.toPlainText()

    # Payload while the RIS lookup is still in flight: the mismatching date must not cancel it.
    win._exam_date_field.setText("2026-12-19")
    win._invalidate_prior()
    assert win._comparison == ""
    assert win.apply_workstation_payload(payload, sync_ris=True) is True
    assert win._exam_date_field.text() == "2026-12-18"
    _wait_prior(win)
    assert win._comparison == comparison
    text = win._report_edit.toPlainText()
    assert ">    2024/05/01 : BI-RADS category 2" in text

    # Progress is recorded against the exam day the draft was published for.
    assert win._current_prior_case == (case.key, "2026-12-19", 1)
    assert store.latest(shared, "read", case).state == "reading"

    # The draft still reaches the report, ODT, upload, RIS and clipboard; references never do.
    assert win.finish_and_submit() is True
    (tmp_path / "out.odt").write_bytes(uploads[0])
    with zipfile.ZipFile(tmp_path / "out.odt") as zf:
        odt_xml = zf.read("content.xml").decode("utf-8")
    for target in (ris_writes[0], clips[0], odt_xml, win._report_edit.toPlainText()):
        assert "2024/05/01 : BI-RADS category 2" in target
        for forbidden in ("secret_ref_note", "excision 2022", "Rt 2cm", "Rt UOQ"):
            assert forbidden not in target
    assert store.latest(shared, "read", case).state == "sent"
    win.close()


# 11. 換病人或換檢查單仍然清掉並重新載入備稿
def test_patient_or_accession_switch_still_clears_and_reloads_draft(tmp_path, monkeypatch):
    _qapp()
    shared, _ = _setup_env(tmp_path, monkeypatch, role="doctor")
    first = sync.Case.identify("0012345", "MG-SW01", "2026-12-19")
    store.publish_draft(shared, first, prior_base=sync.Snapshot(first), draft_base=0,
                        result=sync.Result("found", (sync.Prior("2024-05-01", "internal", "reported", "2"),)),
                        reference=store.Reference(), assistant=sync.ASSISTANTS[0])
    second = sync.Case.identify("0012345", "MG-SW02", "2026-12-19")
    store.publish_draft(shared, second, prior_base=sync.Snapshot(second), draft_base=0,
                        result=sync.Result("found", (sync.Prior("2022-03-03", "internal", "reported", "1"),)),
                        reference=store.Reference(), assistant=sync.ASSISTANTS[0])
    demo = {"ok": True, "patientId": "0012345", "accessionNo": "MG-SW01", "examDate": "2026-12-19",
            "orderName": "乳房攝影", "doctorName": rp_config.DEFAULT_RADIOLOGIST, "demographicsComplete": True}
    win = RightPcMainWindow(
        config_getter=lambda: dict(rp_config.DEFAULT_CONFIG),
        stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(demo),
        clipboard_writer=lambda _t: None,
    )
    win._handoff_recorder = handoff_progress.Recorder(run=lambda fn: None)
    win.add_finding("mass", dict(_MASS))
    win.apply_ris_demographics(demo)
    _wait_prior(win)
    assert "2024/05/01 : BI-RADS category 2" in win._comparison

    # Another accession of the same patient: old draft cleared, the new one loaded.
    demo2 = dict(demo, accessionNo="MG-SW02")
    assert win.apply_ris_demographics(demo2) is True
    assert win._comparison == "" and win._applied_prior is None and win._current_prior_case is None
    _wait_prior(win)
    assert "2022/03/03 : BI-RADS category 1" in win._comparison
    assert "2024/05/01" not in win._comparison

    # Another patient with no draft: comparison cleared and stays cleared.
    demo3 = dict(demo, patientId="0099999", accessionNo="MG-SW03")
    assert win.apply_ris_demographics(demo3) is True
    _wait_prior(win)
    assert "2022/03/03" not in win._comparison and "2024/05/01" not in win._comparison
    assert win._current_prior_case is None

    # Editing the PID or accession field directly still invalidates at once.
    win.apply_ris_demographics(demo2)
    _wait_prior(win)
    assert "2022/03/03" in win._comparison
    win._acc_field.setText("MG-SW09")
    assert win._comparison == "" and win._applied_prior is None
    win.apply_ris_demographics(demo2)
    _wait_prior(win)
    assert "2022/03/03" in win._comparison
    win._pid_field.setText("0011111")
    assert win._comparison == "" and win._applied_prior is None
    win.close()


# 當日名單索引 (ms-list) 仍在 PACS 批次查詢後發布；寫入失敗必須提醒助理，不再靜默略過。
def _day_rows():
    from bridge import prior_batch as batch
    return [batch.Row("0012345", "MG-A1", "20261219"), batch.Row("0012346", "MG-A2", "20261219")]


def test_day_list_publish_success_and_no_folder(tmp_path):
    from datetime import date
    rows = _day_rows()
    day = date.today().isoformat()
    assert store.publish_day_list(None, rows, day) == ""
    shared = tmp_path / "shared"
    shared.mkdir()
    assert store.publish_day_list(shared, rows, day) == ""
    wl = store.read_list(shared, day)
    assert wl is not None and len(wl.entries) == 2
    # Publishing the same list again is a no-op success.
    assert store.publish_day_list(shared, rows, day) == ""


def test_day_list_publish_failure_returns_warning_and_logs(tmp_path, monkeypatch, caplog):
    import logging
    from datetime import date
    rows = _day_rows()
    day = date.today().isoformat()
    blocked = tmp_path / "not-a-folder"
    blocked.write_text("x")  # a file where the shared folder should be -> OSError
    with caplog.at_level(logging.WARNING, logger=store.__name__):
        warning = store.publish_day_list(blocked, rows, day)
    assert warning.startswith(store.LIST_PUBLISH_FAILED)
    assert "當日名單索引寫入 NAS 共用資料夾失敗" in warning
    assert "原因：" in warning
    assert any("ms-list" in rec.getMessage() for rec in caplog.records)

    def boom(*a, **k):
        raise store.Conflict("名單索引同時被更新，請重新整理後再匯入。")

    monkeypatch.setattr(store, "publish_list", boom)
    warning = store.publish_day_list(tmp_path, rows, day)
    assert "同時被更新" in warning

    bad = [type("R", (), {"pid": "x", "acc": "y", "exam": "z"})()]
    monkeypatch.undo()
    assert store.publish_day_list(tmp_path, bad, day).startswith(store.LIST_PUBLISH_FAILED)


def _drive_batch(tmp_path, monkeypatch, nas):
    """Run ReviewWindow.ready through the real Busy worker with PACS stubbed."""
    import time
    pytest.importorskip("tkinter")
    from bridge import prior_batch as batch
    from bridge import prior_review_window as ui

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    rows = _day_rows()
    people = batch.patients(rows)
    monkeypatch.setattr(ui.messagebox, "askokcancel", lambda *a, **k: True)
    warnings = []
    monkeypatch.setattr(ui.messagebox, "showwarning",
                        lambda title, msg, **k: warnings.append((title, msg)))
    monkeypatch.setattr(batch, "execute",
                        lambda proc, ppl, progress=None: batch.Run([batch.Outcome(state="none") for _ in ppl]))
    monkeypatch.setattr(review, "save_batch",
                        lambda *a, **k: {"found": 0, "none": len(rows), "failed": 0, "errors": 0})
    class InlineBusy:
        """Run the batch inline: Tk's after() polling is not exercised here."""
        active = False

        def run(self, fn, done, fail, failure="", progress=None):
            try:
                value = fn()
            except Exception as exc:  # pragma: no cover - surfaces as test failure
                return fail(str(exc) or failure)
            done(value)

    root = ui.tk.Tk()
    root.withdraw()
    try:
        win = ui.ReviewWindow(ui.tk.Toplevel(root), lambda: nas)
        win.busy = InlineBusy()
        win.folder = nas
        win.ready((rows, people, (None, "")))
        root.update()
        status_text = win.import_status.get()
        win.win.destroy()
    finally:
        root.destroy()
    return warnings, status_text


def test_review_window_warns_when_day_list_publish_fails(tmp_path, monkeypatch):
    from datetime import date
    blocked = tmp_path / "nas-file"
    blocked.write_text("x")
    warnings, status_text = _drive_batch(tmp_path, monkeypatch, blocked)
    assert len(warnings) == 1
    title, msg = warnings[0]
    assert title == "請核對匯入結果"
    assert "當日名單索引寫入 NAS 共用資料夾失敗" in msg
    assert "本次匯入" in msg
    assert "當日名單索引寫入 NAS 共用資料夾失敗" in status_text
    assert date.today()  # index day is today; nothing was written


def test_review_window_publishes_day_list_quietly_on_success(tmp_path, monkeypatch):
    from datetime import date
    nas = tmp_path / "nas"
    nas.mkdir()
    warnings, status_text = _drive_batch(tmp_path, monkeypatch, nas)
    assert warnings == []
    assert "當日名單索引" not in status_text
    assert "本次匯入" in status_text
    wl = store.read_list(nas, date.today().isoformat())
    assert wl is not None and len(wl.entries) == 2
