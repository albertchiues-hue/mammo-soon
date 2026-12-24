"""RIS 自動暫存與 PACS 換片兩條分支合併後的交界：一套檢查日判斷、批次結果與結束流程。全部使用虛構資料。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from test_image_request import Station, make_controller, quitting, row as ris_row  # noqa: F401  (fixtures)
from test_ris_staging import (  # noqa: F401  (fixtures)
    ASKED, FOUND, PACS_CASE, TARGET, WHO, WITH_PACS, Port, env, local_record, publish, row, window)
from test_ris_staging_rereview import ASK, PACS, physician, read, session_with  # noqa: F401  (fixtures)
from test_ris_staging_rereview4 import OTHER_DAY, names, unguarded_list

from app import handoff_progress
from bridge import (
    exam_day, handoff_pipeline as pipeline, handoff_role, handoff_status as status, handoff_store as store,
    prior_comparison as prior, prior_review as review, prior_sync as sync, ris_follow)

PACS_OTHER_DAY = sync.Case(PACS_CASE.key, OTHER_DAY.exam)
CLASH = exam_day.DAY_CLASH


# ------------------------------------------------------------------ the PACS accession counts, too


@pytest.fixture
def pacs_clash(env):
    """Only the PACS accession of the order is known, and with another exam day."""
    sync.publish(env, sync.Snapshot(PACS_OTHER_DAY), FOUND, assistant=WHO)
    return env


def test_other_day_under_the_pacs_accession_stops_the_assistant(pacs_clash, tmp_path):
    before = names(pacs_clash)
    session, _folder = session_with(pacs_clash, tmp_path, local_record())
    session.on_reading(read(WITH_PACS))
    assert session.work is None and session.blocked() and session.message.startswith(CLASH)
    with pytest.raises(exam_day.ExamChanged):
        publish(pacs_clash, target=WITH_PACS)
    with pytest.raises(exam_day.ExamChanged):
        store.link(pacs_clash, PACS_CASE, TARGET.case)
    assert names(pacs_clash) == before


def test_other_day_under_the_pacs_accession_stops_the_physician(pacs_clash):
    found = prior.lookup(*ASK, PACS, screen=True)
    assert found.exam_conflict and not found.verified and found.block == "" and found.message.startswith(CLASH)
    handoff_role.set_role("doctor")
    told = handoff_progress.claim(TARGET.case.key, TARGET.exam, screen=True, alias=PACS_CASE)
    assert told.startswith(CLASH) and not list(pacs_clash.glob("ms-read-*"))


@pytest.mark.parametrize("when", ["before", "row", "last look"])
def test_other_day_under_the_pacs_accession_stops_the_automatic_write(env, monkeypatch, when):
    pub = publish(env, target=TARGET)  # the pair is not known yet

    def clash():
        unguarded_list(env, case=PACS_OTHER_DAY)

    port = Port(before=clash if when == "row" else None)
    if when == "before":
        clash()
    elif when == "last look":
        keep = store.record_text
        monkeypatch.setattr(store, "record_text", lambda *a: (keep(*a), clash()))
    out = pipeline.verify_and_stage(env, pub, WITH_PACS, port, auto=True, imaged="B")
    assert port.orders == [] and CLASH in out.message and out.state != "saved"
    assert pipeline.blocked(env, pub, alias=PACS_CASE).startswith(CLASH)
    assert pipeline.mark_manual_saved(env, pub, PACS_CASE).message.startswith(CLASH)


def test_board_looks_at_both_names_of_an_order(env):
    publish(env, target=WITH_PACS)
    store.publish_list(env, "2026-12-19", [PACS_CASE])
    assert status.board(env, "2026-12-19").cases[0].state != status.CHECK
    unguarded_list(env, case=PACS_OTHER_DAY)
    shown, = status.board(env, "2026-12-19").cases
    assert shown.state == status.CHECK and shown.note.startswith(CLASH)


# ------------------------------------------------------------------ every RIS file goes through the check


def test_ris_files_are_not_written_for_an_order_with_two_days(env):
    pub = publish(env)
    intent = store.add_receipt(env, TARGET.case, 1, "staging", store.new_op(), base=0)
    seen = sync.Snapshot(PACS_CASE, 1, FOUND)
    unguarded_list(env)
    before = names(env)
    for write in (lambda: store.record_text(env, intent, "x"),
                  lambda: store.link(env, PACS_CASE, TARGET.case),
                  lambda: store.add_progress(env, TARGET.case, 1, "reading", base=0),
                  lambda: store.add_receipt(env, TARGET.case, 1, "staging", store.new_op(), base=1)):
        with pytest.raises(exam_day.ExamChanged):
            write()
    assert store.publish_side(env, TARGET.case, "B", "", prior=pub.prior.revision, draft=1) is False
    store.record_moved(env, seen, TARGET.case)  # says so in the log only
    assert names(env) == before


def test_result_of_a_write_is_recorded_although_the_day_came_into_doubt(env):
    pub = publish(env)

    class Late(Port):
        def stage_once(self, order):
            unguarded_list(env)
            return super().stage_once(order)

    port = Late()
    out = pipeline.verify_and_stage(env, pub, TARGET, port, auto=True, imaged="B")
    assert len(port.orders) == 1 and out.state == "saved"
    assert [r.state for r in store.receipts(env, TARGET.case)] == ["staging", "saved"]
    # Nothing new begins, and the board asks for a person.
    with pytest.raises(exam_day.ExamChanged):
        store.add_receipt(env, TARGET.case, 1, "saved", store.new_op(), base=2, source="manual")
    assert status.case_state(env, TARGET.case).state == status.CHECK


# ------------------------------------------------------------------ batch result and local records


def test_order_imported_again_with_another_day_is_no_match(env, tmp_path):
    session, folder = session_with(env, tmp_path, local_record())
    session.on_reading(read(TARGET))
    session.set_state("first")
    again = SimpleNamespace(pid=TARGET.pid, acc=TARGET.acc, exam=OTHER_DAY.exam)
    out = SimpleNamespace(state="none", priors=[], reason="", study_key=lambda _row: "", sides=lambda _row: (None, ""))
    assert review.save_batch([again], [(TARGET.pid, "")], [out], folder=folder)["clashes"] == 1
    record, = review.load_all(folder)
    assert record.exam == TARGET.exam and record.other_exams == (OTHER_DAY.exam,)
    assert ris_follow.match([record], TARGET) == (None, CLASH)
    with pytest.raises(sync.Conflict):  # opened before the second import
        session.complete(WHO)
    assert not list(env.glob("ms-draft-*"))


# ------------------------------------------------------------------ RIS screen and image requests


def test_second_day_is_seen_when_the_row_changes_the_form_of_the_accession() -> None:
    s = Station("accepted")
    s.post.cancel_answer = "cancelled"
    s.run()
    s.row = ris_row("1")
    s.run()
    sent = len(s.post.packets)
    s.row = ris_row("1", accessionNo="1", examDate="2026.12.18 09:00")
    s.run(5.0)
    assert len(s.post.packets) == sent and any("資料異常" in text for text in s.service.warnings)


# ------------------------------------------------------------------ ending the program during a temp-save


@pytest.fixture
def staging(window, env):
    """An assistant window whose temp-save waits for RIS on its own thread, as in the program."""
    asked, answer, threads = threading.Event(), threading.Event(), []

    class Slow(Port):
        def stage_once(self, order):
            asked.set()
            assert answer.wait(10)
            return super().stage_once(order)

    def start(job):
        threads.append(threading.Thread(target=job, daemon=True))
        threads[-1].start()

    win = window(Slow(), run_stage=start)
    win.session.set_state("first")
    win._complete()
    assert asked.wait(10) and win.session.staging
    yield SimpleNamespace(win=win, answer=answer, join=lambda: [t.join(10) for t in threads],
                          states=lambda: [r.state for r in store.receipts(env, TARGET.case)])
    answer.set()
    [t.join(10) for t in threads]


def test_quitting_waits_for_the_receipt_of_a_temp_save(quitting, staging):
    from app import main as rp_main

    q, q.ctrl._assistant_window = quitting, staging.win
    q.ended.set()
    staging.win.show()
    q.ctrl.quit()
    q.now[0] += rp_main.QUIT_WAIT_S + 1
    assert q.ctrl._finish_quit() is False and q.shown == [] and not staging.win.isVisible()
    q.ctrl._open_assistant_handoff()
    q.ctrl._open_handoff_board()
    assert not staging.win.isVisible() and q.ctrl._handoff_board is None
    staging.answer.set()
    staging.join()
    assert q.ctrl._finish_quit() is True
    assert q.shown == ["quit"] and staging.states() == ["staging", "saved"] and q.logged() == ""
    q.events()
    assert not staging.win._poll_timer.isActive()  # nothing starts again


def test_quitting_says_when_the_temp_save_did_not_answer(quitting, staging):
    from app import main as rp_main

    q, q.ctrl._assistant_window = quitting, staging.win
    q.ctrl.quit()
    q.now[0] += rp_main.QUIT_STAGE_WAIT_S
    assert q.ctrl._finish_quit() is True
    assert q.shown == [rp_main.QUIT_UNCONFIRMED + "\n" + rp_main.QUIT_STAGE_UNCONFIRMED, "quit"]
    assert "RIS 自動暫存仍未回覆" in q.logged() and TARGET.pid not in q.logged()


def test_windows_shutting_down_gives_the_temp_save_its_time(quitting, staging, monkeypatch):
    q, q.ctrl._assistant_window = quitting, staging.win
    q.ended.set()
    monkeypatch.setattr(q.ctrl.qt_app, "exec", lambda: 0, raising=False)
    threading.Timer(0.2, staging.answer.set).start()
    assert q.ctrl.run() == 0
    assert staging.states() == ["staging", "saved"] and q.logged() == ""


# ------------------------------------------------------------------ the screening dialog


@pytest.mark.parametrize("role", ["", "doctor"])
def test_screening_report_is_not_written_for_an_order_with_two_days(pacs_clash, quitting, monkeypatch, role):
    from app import main as rp_main
    from app.ui_benign import ScreeningDialog
    from bridge import mammo_ris_inject as ris

    if role:
        handoff_role.set_role(role)
    ctrl, told = quitting.ctrl, []
    demo = {"ok": True, "patientId": TARGET.pid, "accessionNo": TARGET.acc, "screenAccession": TARGET.acc,
            "examDate": TARGET.exam, "doctorName": rp_main.DEFAULT_RADIOLOGIST}
    monkeypatch.setattr(ris, "read_ris_patient_demographics", lambda: dict(demo))
    monkeypatch.setattr(ris, "inject_mammo_report", lambda *_a, **_k: pytest.fail("written"))
    monkeypatch.setattr(rp_main, "is_radiologist_allowed", lambda _name: True)
    monkeypatch.setattr(ctrl._QMessageBox, "warning", lambda _p, _t, text, *_a: told.append(text))
    ctrl._benign_dialog = dialog = ScreeningDialog("light", "Test", lambda _t: True, exam_date=TARGET.exam)
    dialog.show()
    dialog.apply_prior(prior.lookup(*ASK, PACS, screen=True))
    assert ctrl._submit_screening(dict(demo, existingHash="0"), demo, "text") is False
    assert len(told) == 1 and told[0].startswith(CLASH) and "未注入" in told[0]
    dialog.close()
