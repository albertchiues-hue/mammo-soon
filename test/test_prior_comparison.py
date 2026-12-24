from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

from bridge import handoff_store as store  # noqa: E402
from bridge import prior_batch as batch  # noqa: E402
from bridge import prior_comparison as prior  # noqa: E402
from bridge import prior_sync as sync  # noqa: E402

IDS = ("0012345", "MG-000001", "2026-12-16")


def _publish(folder, result):
    case = sync.Case.identify(*IDS)
    signer = "" if result.state == "failed" else sync.ASSISTANTS[0]
    sync.publish(folder, sync.Snapshot(case), result, assistant=signer)


def test_block_lists_only_the_three_newest_priors():
    result = sync.Result("found", (
        sync.Prior("2021-01-04", "internal", "reported", "1"),
        sync.Prior("2025-03-01", "internal", "reported", "2"),
        sync.Prior("2022-01-05", "internal", "unknown"),
        sync.Prior("2023-01-10", "external", "image_only"),
        sync.Prior("2024-02-15", "internal", "reported", "4A"),
    ))
    assert prior.comparison_block(result) == (
        "> Comparison with previous study: Yes:\n"
        ">    2025/03/01 : BI-RADS category 2\n"
        ">    2024/02/15 : BI-RADS category 4A\n"
        ">    2023/01/10 : 外院片"
    )


def test_failed_query_is_written_as_unknown_prior():
    assert prior.comparison_block(sync.Result("failed")) == (
        "> Comparison with previous study: No 無法獲知是否有舊片"
    )
    assert prior.comparison_block(sync.Result("first")) == (
        "> Comparison with previous study: No 第一次篩檢"
    )
    assert prior.comparison_block(sync.Result("none")) == (
        "> Comparison with previous study: No 無法取得舊片"
    )


def test_failed_lookup_prefills_and_still_asks_for_manual_check(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    _publish(tmp_path, sync.Result("failed"))
    got = prior.lookup(*IDS)
    assert got.block == "> Comparison with previous study: No 無法獲知是否有舊片"
    assert "人工核對" in got.message
    assert got.imaged_side == ""  # a failed query never picks the imaged side


def test_missing_draft_still_prefills_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    got = prior.lookup(*IDS)
    assert got.block == ""
    assert "尚無助理備稿" in got.message


def test_order_with_another_exam_day_on_the_nas_is_an_anomaly_not_a_missing_draft(tmp_path, monkeypatch):
    """A second exam day, from a record or from a list, is said as such and nothing is prefilled."""
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    _publish(tmp_path, sync.Result("first"))
    got = prior.lookup(IDS[0], IDS[1], "2026-12-15")
    assert got.exam_conflict and not got.verified and not got.block
    assert all(text in got.message for text in ("資料異常", "2026-12-15", "2026-12-16", "人工檢查"))

    row = batch.Row("0012345", "MG-000009", "20261214")
    assert store.publish_day_list(tmp_path, [row], "2026-12-14") == ""
    assert prior.lookup("0012345", "MG-000009", "2026-12-15").exam_conflict
    assert "尚無助理備稿" in prior.lookup("0012345", "MG-000009", "2026-12-14").message


def test_draft_is_not_prefilled_when_a_list_contradicts_its_exam_day(tmp_path, monkeypatch):
    """The record fits what RIS shows, so reading it alone looks fine."""
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    case, other = sync.Case.identify(*IDS), sync.Case.identify(*IDS[:2], "2026-12-15")
    done = sync.Completion(sync.ASSISTANTS[0], "2026-12-16T10:00:00")
    sync._publish(sync._path(tmp_path, case.key, 1), sync._encode(sync.Snapshot(case, 1, sync.Result("first"), done)))
    sync._publish(store._list_path(tmp_path, "2026-12-16", 1),
                  store._encode_list(store.merge_list(None, "2026-12-16", [other])))
    got = prior.lookup(*IDS)
    assert got.exam_conflict and not got.verified and not got.block


def test_damaged_registration_is_not_a_missing_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    _publish(tmp_path, sync.Result("first"))
    next(tmp_path.glob("ms-exam-*")).write_bytes(b"{")
    got = prior.lookup(*IDS)
    assert not got.verified and not got.block and not got.exam_conflict and "損壞" in got.message


# ---------------------------------------------------------------- the draft in the main window

MASS = {"type": "mass", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "3.0",
        "shape": "irregular", "margin": "spiculated", "density": "high density", "size": "1.5"}


@pytest.fixture
def window(tmp_path, monkeypatch):
    import app.config as rp_config
    from app.stats_store import StatsStore
    from app.ui_main_window import RightPcMainWindow
    from PySide6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(sync, "configured_folder", lambda: shared)
    for acc, day, grade in (("MG-000001", "2024-05-01", "2"), ("MG-000002", "2022-03-03", "1")):
        case = sync.Case.identify(IDS[0], acc, IDS[2])
        result = sync.Result("found", (sync.Prior(day, "internal", "reported", grade),))
        sync.publish(shared, sync.Snapshot(case), result, assistant=sync.ASSISTANTS[0])
    demo = {"ok": True, "patientId": IDS[0], "accessionNo": IDS[1], "examDate": IDS[2], "patientName": "TEST",
            "orderName": "乳房攝影", "doctorName": rp_config.DEFAULT_RADIOLOGIST, "demographicsComplete": True}
    win = RightPcMainWindow(
        config_getter=lambda: dict(rp_config.DEFAULT_CONFIG), stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(demo), clipboard_writer=lambda _t: None,
    )
    win.demo = demo
    yield win
    win.close()


def _wait_prior(win):
    from PySide6.QtTest import QTest

    for _ in range(150):
        if not win._prior_loading:
            break
        QTest.qWait(20)
    assert not win._prior_loading


def _payload(day):
    from workstation.schema import encode_payload

    return encode_payload([MASS], study_date=day, pid_candidates=[IDS[0]])


def test_other_date_from_the_workstation_keeps_the_draft_and_warns(window):
    window.apply_ris_demographics(window.demo)
    _wait_prior(window)
    comparison = window._comparison
    assert "2024/05/01 : BI-RADS category 2" in comparison
    window._density.set_current("d")

    assert window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=False) is True
    assert window._exam_date_field.text() == "2026-12-15"
    assert window._comparison == comparison and window._density.current() == "d"
    assert "2024/05/01 : BI-RADS category 2" in window._report_edit.toPlainText()
    status = window._status_banner._text_lbl.text()
    assert "2026-12-15" in status and "2026-12-16" in status and "請確認攝影日期" in status

    window._exam_date_field.setText("2026-12-14")  # nor by hand
    assert window._comparison == comparison

    assert window.apply_workstation_payload(_payload("2026-12-16"), sync_ris=False) is True
    assert "請確認攝影日期" not in window._status_banner._text_lbl.text()


def test_other_date_does_not_cancel_a_lookup_in_progress(window):
    assert window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True) is True
    assert window._exam_date_field.text() == "2026-12-15"
    _wait_prior(window)
    assert "2024/05/01 : BI-RADS category 2" in window._comparison
    assert "2024/05/01 : BI-RADS category 2" in window._report_edit.toPlainText()


def test_other_accession_or_patient_still_clears_the_draft(window):
    window.apply_ris_demographics(window.demo)
    _wait_prior(window)
    window.apply_ris_demographics({**window.demo, "accessionNo": "MG-000002"})
    assert window._comparison == ""
    _wait_prior(window)
    assert "2022/03/03" in window._comparison and "2024/05/01" not in window._comparison
    window._pid_field.setText("0099999")
    assert window._comparison == "" and window._ris_exam_day == ""


def _status(win):
    return win._status_banner._text_lbl.text()


def test_failed_reload_keeps_the_draft_that_was_read_before(window, monkeypatch):
    result = sync.Result("found", (sync.Prior("2024-05-01", "internal", "reported", "2"),), mastectomy=("L",))
    case = sync.Case.identify(*IDS)
    folder = sync.configured_folder()
    sync.publish(folder, sync.read(folder, case), result, assistant=sync.ASSISTANTS[0])
    window.apply_ris_demographics(window.demo)
    _wait_prior(window)
    before = (window._comparison, window._mastectomy, window._imaged_side, window._exam_side.currentData())
    assert "2024/05/01" in before[0] and before[1:] == (("L",), "R", "R")

    def offline():
        raise OSError("NAS offline")

    monkeypatch.setattr(sync, "configured_folder", offline)
    assert window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True) is True
    assert "正在核對助理備稿" in _status(window) and "已保留" not in _status(window)  # not known yet
    _wait_prior(window)
    assert (window._comparison, window._mastectomy, window._imaged_side, window._exam_side.currentData()) == before
    assert "2024/05/01 : BI-RADS category 2" in window._report_edit.toPlainText()
    assert "2026-12-15" in _status(window) and "無法重新核對" in _status(window)
    assert "人工核對" in window._prior_note.text() and "全乳切除" in window._prior_note.text()

    # Another accession never inherits it
    window.apply_ris_demographics({**window.demo, "accessionNo": "MG-000002"})
    _wait_prior(window)
    assert window._comparison == "" and window._mastectomy == ()


def test_date_warning_tells_what_became_of_the_draft(window, monkeypatch):
    window._confirm_apply_prior = lambda _result: True  # a newer version is offered, never put in unasked
    window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True)
    _wait_prior(window)
    assert "已帶入舊片資料" in _status(window) and "2026-12-15" in _status(window)
    window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True)
    _wait_prior(window)
    assert "助理備稿已保留" in _status(window)

    folder, case = sync.configured_folder(), sync.Case.identify(*IDS)
    newer = sync.Result("found", (sync.Prior("2025-05-01", "internal", "reported", "1"),))
    sync.publish(folder, sync.read(folder, case), newer, assistant=sync.ASSISTANTS[0])
    window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True)
    _wait_prior(window)
    assert "助理備稿已更新" in _status(window) and "2025/05/01" in window._comparison

    window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True)
    window._set_status("other", "danger")  # said meanwhile: not replaced by the older notice
    _wait_prior(window)
    assert _status(window) == "other"


def test_date_warning_without_a_draft_does_not_claim_one(window, monkeypatch):
    monkeypatch.setattr(sync, "configured_folder", lambda: None)
    window.apply_workstation_payload(_payload("2026-12-15"), sync_ris=True)
    _wait_prior(window)
    assert "已保留" not in _status(window) and "未設定舊片同步資料夾" in _status(window)


def test_second_exam_day_from_ris_keeps_the_draft_but_never_looks_normal(window):
    """The same order is read once more and RIS now names another day. That is a data anomaly, not a
    correction: the draft stays (the physician decides), marked, until RIS shows the first day again."""
    window.apply_ris_demographics(window.demo)
    _wait_prior(window)
    comparison = window._comparison
    assert "2024/05/01" in comparison
    for _ in range(2):  # reading it again does not make the second day the known one
        window.apply_ris_demographics({**window.demo, "examDate": "2026-12-14"})
        _wait_prior(window)
        assert window._comparison == comparison
        for text in (_status(window), window._prior_note.text()):
            assert all(part in text for part in ("資料異常", "2026-12-16", "2026-12-14", "人工檢查"))
    window.apply_ris_demographics(window.demo)
    _wait_prior(window)
    assert "資料異常" not in window._prior_note.text() and window._comparison == comparison


def test_order_opened_with_an_exam_day_the_nas_does_not_have_is_shown_as_an_anomaly(window):
    window.apply_ris_demographics({**window.demo, "examDate": "2026-12-14"})
    _wait_prior(window)
    assert window._comparison == ""
    assert "資料異常" in _status(window) and "2026-12-16" in window._prior_note.text()


def test_anomaly_is_said_next_to_a_report_written_by_hand_too(window):
    window.apply_ris_demographics({**window.demo, "examDate": "2026-12-14"})
    window._report_manual_override = True
    _wait_prior(window)
    assert "資料異常" in window._prior_note.text()


def test_second_exam_day_of_one_order_does_not_follow_to_the_next(window):
    window.apply_ris_demographics(window.demo)
    _wait_prior(window)
    window.apply_ris_demographics({**window.demo, "accessionNo": "MG-000002"})
    _wait_prior(window)
    assert "2022/03/03" in window._comparison and "資料異常" not in window._prior_note.text()
