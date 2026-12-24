"""第二次複審 N01–N10 與 M5、M6 的回歸測試。全部使用虛構資料，不連線 RIS。"""
from __future__ import annotations

import dataclasses
import os
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from test_ris_staging import (  # noqa: F401  (fixtures)
    FORMAL_COMPARISON, FOUND, MARKERS, ORDER, OTHER, PACS_CASE, TARGET, WHO, WITH_PACS, Port, endpoint, env,
    local_record, publish, row, run, window, _finish, _reply, _staged)

from app import config as rp_config, handoff_progress
from app.report_generator import density_line, report_header, staged_report
from app.ui_benign import ScreeningDialog
from app.ui_main_window import RightPcMainWindow, StatsStore
from bridge import (
    assistant_session as session_mod, handoff_pipeline as pipeline, handoff_role, handoff_status as status,
    handoff_store as store, mammo_ris_inject as ris, prior_comparison as prior, prior_review as review,
    prior_sync as sync, ris_follow)

ASK = (TARGET.pid, TARGET.acc, TARGET.exam)
PACS = TARGET.acc + "001"
NEWER = sync.Result("found", (sync.Prior("2025-01-02", "internal", "reported", "1"),))
FORMAL = report_header(ORDER, "B", FORMAL_COMPARISON, "b") + "\n> Left breast: synthetic finding."


def session_with(env, tmp_path, *records):
    """A session on real local records, which a later batch can replace."""
    folder = tmp_path / "review"
    for record in records:
        review.save(record, folder)
    return session_mod.AssistantSession(lambda: env, lambda: review.load_all(folder), local=tmp_path / "local",
                                        review_folder=folder), folder


def read(target):
    return ris_follow.Reading(True, target)


# ------------------------------------------------------------------ N01: a suffix proves nothing


def test_n01_suffix_without_the_ris_pair_borrows_nothing(env, tmp_path):
    session, folder = session_with(env, tmp_path, local_record(acc=PACS))
    plain = ris_follow.verify(row(accessionNo=TARGET.acc, imageAccessNo="")).target
    assert plain.image == "" and not ris_follow.same(plain, TARGET.pid, PACS, TARGET.exam)
    session.on_reading(read(plain))
    assert session.work.unqueried and session.work.imaged == "" and "RIS 未提供對照" in session.message
    session.set_state("first")
    session.complete(WHO)
    assert [r.status for r in review.load_all(folder)] != ["published"]
    assert store.listing(env).links == set()
    port = Port()
    assert session.stage(port, auto=True).state == "manual" and port.orders == []


def test_n01_pair_that_ris_gives_later_is_looked_up_again(env, tmp_path):
    readings = []
    follower = ris_follow.Follower.__new__(ris_follow.Follower)
    follower.seq, follower.last, follower.stable, follower.deliver = 1, None, None, readings.append
    for reading in (read(TARGET), read(TARGET), read(WITH_PACS), read(WITH_PACS), read(WITH_PACS)):
        follower._done(1, reading)
    assert [r.target.image for r in readings] == ["", PACS]

    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(readings[0])
    assert session.work.unqueried
    session.on_reading(readings[1])
    assert not session.work.unqueried and session.work.imaged == "B"
    # With edits: they stay, and the assistant is told to look again.
    session, _folder = session_with(env, tmp_path / "second", local_record(acc=PACS))
    session.on_reading(readings[0])
    session.set_state("first")
    session.on_reading(readings[1])
    assert session.work.result().state == "first" and session.work.newer.imaged == "B"
    assert session_mod.PAIR_ADDED in session.message
    with pytest.raises(ValueError):
        session.complete(WHO)  # M06: the query result was not looked at yet
    session.keep_edits()
    session.complete(WHO)
    assert session.stage(Port(), auto=True).state == "saved"


# ------------------------------------------------------------------ N02: imaged side is not the history


@pytest.mark.parametrize("images, removed, side, why", [
    ((2, 2), (), "B", ""), ((0, 0, 2), (), "B", ""), ((2, 0), ("L",), "R", ""),
    ((2, 0), (), "", prior.SIDE_CONFLICT), ((2, 2), ("R",), "", prior.SIDE_CONFLICT),
    ((2, 2, 0, 1), (), "", prior.SIDE_UNPROVEN), (None, (), "", prior.SIDE_UNPROVEN),
    # One breast was removed and nothing contradicts it.
    (None, ("R",), "L", ""),
])
def test_n02_physician_gets_a_side_only_when_the_images_agree(env, tmp_path, images, removed, side, why):
    session, _folder = session_with(env, tmp_path, local_record(images=images))
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.set_sides(mastectomy=removed)
    session.complete(WHO)
    found = prior.lookup(*ASK, screen=True)
    assert found.ready and found.imaged_side == side and found.block
    assert (why in found.message) if why else ("側別" not in found.message)
    # The screening report cannot be written before somebody chooses.
    QApplication.instance() or QApplication([])
    dialog = ScreeningDialog("light", "Test", lambda _t: True)
    dialog._handoff_recorder = handoff_progress.Recorder(run=lambda _job: None)
    dialog.apply_prior(found)
    assert dialog.side.currentData() == side and dialog.copy_button.isEnabled() is bool(side)
    dialog.close()
    for path in env.iterdir():
        assert b"0012345" not in path.read_bytes() and b"Mg-0001" not in path.read_bytes()


def test_n02_draft_without_image_evidence_leaves_the_side_open(env):
    publish(env)  # nobody asked PACS on this PC, or an older build published it
    found = prior.lookup(*ASK)
    assert found.ready and found.imaged_side == "" and prior.SIDE_UNPROVEN in found.message
    store.record_side(env, TARGET.case, "B", prior=1, draft=1)
    assert prior.lookup(*ASK).imaged_side == "B"
    path = env / f"ms-side-{TARGET.case.key}-00000001.json"
    for bad in (b"{", b"[]", path.read_bytes().replace(b"2026-12-19", b"2026-12-18")):
        path.write_bytes(bad)
        assert prior.lookup(*ASK).imaged_side == ""


def test_n02_review_window_publishes_the_evidence_too(env, tmp_path):
    record = local_record(images=(2, 0))
    folder = tmp_path / "review"
    review.save(record, folder)
    review.publish(record, env, folder=folder, assistant=WHO)
    assert store.read_side(env, TARGET.case, 1).side == "R"
    found = prior.lookup(*ASK)
    assert found.imaged_side == "" and prior.SIDE_CONFLICT in found.message


# ------------------------------------------------------------------ N03: whose images, and which batch


def test_n03_study_key_of_two_records_proves_no_side(env, tmp_path):
    twin = local_record(OTHER)
    twin = dataclasses.replace(twin, study_key="77", images=dataclasses.replace(twin.images, key="77"))
    session, folder = session_with(env, tmp_path, local_record(), twin)
    assert review.image_conflicts(review.load_all(folder)) == {"77"}
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.complete(WHO)
    port = Port()
    assert session.stage(port, auto=True).state == "manual" and port.orders == []
    assert prior.lookup(*ASK).imaged_side == ""


def test_n03_new_batch_while_the_case_is_open_needs_a_new_check(env, tmp_path):
    session, folder = session_with(env, tmp_path, local_record(created="2026-12-19T08:00:00"))
    session.on_reading(read(TARGET))
    session.set_state("first")
    review.save(local_record(images=(2, 0), created="2026-12-19T09:00:00"), folder)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert session.message.startswith(session_mod.RELOADED) and store.read_draft(env, TARGET.case) is None
    assert session.work.result().state == "first" and session.work.newer.imaged == "R"  # edits stay
    session.keep_edits()
    session.complete(WHO)
    assert [r.status for r in review.load_all(folder)] == ["published"]
    # Another batch between publishing and the temp-save.
    review.save(local_record(images=(2, 2), created="2026-12-19T10:00:00"), folder)
    port = Port()
    out = session.stage(port, auto=True)
    assert out.state == "refused" and out.message.startswith(session_mod.RELOADED) and port.orders == []
    assert [r.status for r in review.load_all(folder)] != ["published"]  # nobody looked at that one


def test_n03_batch_written_during_the_publish_is_not_marked(env, tmp_path, monkeypatch):
    session, folder = session_with(env, tmp_path, local_record(created="2026-12-19T08:00:00"))
    session.on_reading(read(TARGET))
    session.set_state("first")
    real = pipeline.publish

    def slow(*args, **kw):
        done = real(*args, **kw)
        review.save(local_record(created="2026-12-19T09:00:00"), folder)
        return done

    monkeypatch.setattr(pipeline, "publish", slow)
    session.complete(WHO)
    assert [r.status for r in review.load_all(folder)] != ["published"]


# ------------------------------------------------------------------ N04: corrections after the link


def test_n04_correction_under_the_pacs_accession_reaches_the_order(env, tmp_path):
    record = local_record(acc=PACS)
    session, folder = session_with(env, tmp_path, record)
    session.on_reading(read(WITH_PACS))
    session.set_state("first")
    pub = session.complete(WHO)
    stored, = review.load_all(folder)
    shown, errors = review.scan(env, [stored])
    base = shown[stored.case.key]
    assert not errors and base.case == stored.case and base.result == pub.prior.result  # not an empty history
    corrected = stored.for_review(sync.Snapshot(stored.case, 9, NEWER))
    assert corrected.result() == NEWER
    done = review.publish(corrected, env, overwrite=True, folder=folder, assistant=WHO, expected=base)
    assert done.case == stored.case and sync.read(env, TARGET.case).result == NEWER
    assert sync.read(env, PACS_CASE).result is None  # nothing is left under the other name
    assert review.draft_outdated(env, stored)
    # Everybody who relies on the draft is told; nothing is staged from it.
    assert "未備稿的新版本" in prior.lookup(*ASK, PACS).message
    assert "另有新版" in status.case_state(env, TARGET.case).note
    port = Port()
    assert "另有新版" in run(env, pub, port).message and port.orders == []
    session.open(WITH_PACS)
    assert "另有新版" in session.message


def test_n04_stale_correction_is_refused(env, tmp_path):
    record = local_record(acc=PACS)
    folder = tmp_path / "review"
    review.save(record, folder)
    stored, = review.load_all(folder)
    base = review.scan(env, [stored])[0].get(stored.case.key) or sync.read(env, stored.case)
    pub = publish(env, target=WITH_PACS)  # drafted and linked after the review window loaded
    assert store.resolve(env, PACS_CASE) == TARGET.case
    with pytest.raises(sync.Conflict):
        review.publish(stored, env, overwrite=True, folder=folder, assistant=WHO, expected=base)
    assert sync.read(env, TARGET.case).revision == pub.prior.revision


def test_n04_result_that_changed_under_the_pacs_accession_is_shown_again(env, tmp_path):
    first = sync.publish(env, sync.Snapshot(PACS_CASE), FOUND, assistant=WHO)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    assert session.work.result().priors == FOUND.priors
    sync.publish(env, first, NEWER, assistant=WHO)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert store.read_draft(env, TARGET.case) is None and store.listing(env).links == set()
    assert session.work.result().priors == NEWER.priors  # M02: what is on screen is the correction
    assert session.complete(WHO).prior.result.priors == NEWER.priors
    assert store.resolve(env, PACS_CASE) == TARGET.case


def test_n04_screen_accession_that_is_another_orders_pacs_form_stops(env, tmp_path):
    store.link(env, PACS_CASE, TARGET.case)
    odd = ris_follow.Target(TARGET.pid, PACS, TARGET.exam)  # a real order with that very number
    assert odd.case == PACS_CASE
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(odd))
    assert session.work is None and session.message == store.LINK_CLASH
    with pytest.raises(ValueError):
        publish(env, target=odd)
    found = prior.lookup(odd.pid, odd.acc, odd.exam, screen=True)
    assert found.message == store.LINK_CLASH and not found.block
    handoff_role.set_role("doctor")
    assert handoff_progress.claim(odd.case.key, odd.exam, screen=True) == store.LINK_CLASH
    assert store.latest(env, "read", TARGET.case) is None  # nothing recorded for the wrong order


def test_n04_order_with_records_of_its_own_never_becomes_an_alias(env):
    odd = ris_follow.Target(TARGET.pid, PACS, TARGET.exam)
    publish(env, target=odd)
    with pytest.raises(ValueError):
        store.link(env, PACS_CASE, TARGET.case)
    with pytest.raises(ValueError):
        publish(env, target=WITH_PACS)
    assert store.listing(env).links == set() and store.read_draft(env, TARGET.case) is None


# ------------------------------------------------------------------ N05: text that somebody changed in RIS


STAGED = staged_report(ORDER, "B", pipeline.stage_comparison(FOUND))
MARK = (store.text_mark(STAGED.splitlines()),)


def test_n05_known_text_is_replaced_whole_and_text_above_it_stays():
    for text in (STAGED, STAGED.replace("\n", " \r\n") + "\n\n"):
        assert ris.replace_mammo_boilerplate(text, FORMAL, MARK)[0] == FORMAL
    typed = "Clinical history: synthetic\n"
    assert ris.replace_mammo_boilerplate(typed + STAGED, FORMAL, MARK)[0] == typed + FORMAL
    # The physician's own composition, comparison or side in Mammo Soon plays no part.
    for formal in (report_header(ORDER, "", "", "d") + "\n> x", report_header(ORDER, "L", FORMAL_COMPARISON, "a") + "\n> x"):
        assert ris.replace_mammo_boilerplate(STAGED, formal, MARK)[0] == formal


@pytest.mark.parametrize("edited", [
    STAGED.replace(density_line("B"), density_line("B", "d")),       # A: another valid density
    STAGED.replace("2024/05/01", "2024/05/11"),                      # A: another valid date
    STAGED.replace("BI-RADS category 2", "BI-RADS category 1"),
    STAGED.replace(density_line("B") + "\n", ""),                    # B: density deleted
    STAGED + "\n> Synthetic remark by the physician.",               # C: typed below
    STAGED.replace("\n\n", "\n\nClinical history: synthetic\n"),
])
def test_n05_changed_text_is_the_physicians_decision(edited):
    assert edited != STAGED
    plain = report_header("", "", "", "b") + "\n> Left breast: synthetic finding."
    for formal in (FORMAL, plain):
        for marks in (MARK, (store.UNKNOWN_TEXT,), ()):  # M07: the same answer without a fingerprint
            assert ris.replace_mammo_boilerplate(edited, formal, marks)[:2] == (None, "STAGED_TEXT_EDITED")


def test_n05_plain_ris_template_is_never_mistaken_for_a_staged_draft():
    native = ("Clinical history: synthetic\n> Comparison with previous study: "
              "No 第一次篩檢/無法取得舊片/無法獲知是否有舊片Yes:\n") + MARKERS
    assert ris.replace_mammo_boilerplate(native + "\nbelow", FORMAL)[:2] == (None, "STAGED_TEXT_EDITED")
    assert ris.replace_mammo_boilerplate(native, FORMAL)[0] == "Clinical history: synthetic\n" + FORMAL


def test_n05_fingerprint_is_kept_per_operation(env):
    pub = publish(env, FOUND)
    port = Port(("not_executed", "FOCUS_CHANGED"))
    run(env, pub, port)
    assert store.staged_texts(env, pub.case) == ()  # known not written
    port = Port()
    run(env, pub, port, retry=True)
    assert store.staged_texts(env, pub.case) == (store.text_mark(port.orders[0].report.splitlines()),)
    assert handoff_progress.staged_texts((pub.case.key, pub.case.exam, 1)) == store.staged_texts(env, pub.case)
    assert handoff_progress.staged_texts(None) == (store.UNKNOWN_TEXT,)  # which case? then nobody knows
    for path in env.glob("ms-text-*"):
        assert b"breast" not in path.read_bytes().lower() and b"0012345" not in path.read_bytes()
    path = env / f"ms-text-{pub.case.key}-00000003.json"
    path.write_bytes(path.read_bytes().replace(b'"draft":1', b'"draft":2'))
    assert store.staged_texts(env, pub.case) == (store.UNKNOWN_TEXT,)
    # An unclear result may have been written.
    other = publish(env, target=OTHER)
    port = Port(("ambiguous", "ROW_MOVED"), reply=row(OTHER))
    pipeline.verify_and_stage(env, other, OTHER, port, auto=True, imaged="B")
    assert len(store.staged_texts(env, other.case)) == 1


def test_n05_no_fingerprint_no_write(env, monkeypatch):
    pub = publish(env)
    monkeypatch.setattr(store, "record_text", lambda *_a: (_ for _ in ()).throw(OSError()))
    port = Port()
    assert run(env, pub, port).state == "failed" and port.orders == []
    assert [r.reason for r in store.receipts(env, pub.case)] == ["", "STOPPED_BEFORE_WRITE"]


# ------------------------------------------------------------------ N06, N08: the physician's side


DEMO = dict(ok=True, patientId=TARGET.pid, accessionNo=PACS, orderAccession=TARGET.acc, screenAccession=TARGET.acc,
            imageAccession=PACS, examDate=TARGET.exam, orderName=ORDER, doctorName=rp_config.DEFAULT_RADIOLOGIST,
            verifiedOrder=dict(pid=TARGET.pid, acc=TARGET.acc, exam=TARGET.exam, image=PACS))


@pytest.fixture
def physician(env, tmp_path, monkeypatch):
    """The real main window; what RIS shows is `demo`, and lookups are applied by hand."""
    QApplication.instance() or QApplication([])
    handoff_role.set_role("doctor")
    out = SimpleNamespace(demo=dict(DEMO), writes=[], asked=[], answer=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", lambda _p, _t, text, *_a: out.asked.append(text) or out.answer)
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *_a: out.asked.append(text))  # no choice there

    def inject(text, pid, **kw):
        out.writes.append(kw)
        return ris.InjectResult(True)

    cfg = dict(rp_config.DEFAULT_CONFIG, auto_clipboard=False, auto_ris_inject=True)
    win = RightPcMainWindow(config_getter=lambda: cfg, stats_store=StatsStore(tmp_path / "stats.db"),
                            ris_demographics_reader=lambda: dict(out.demo), ris_injector=inject,
                            clipboard_writer=lambda _t: None)
    win._handoff_recorder = handoff_progress.Recorder(run=lambda job: job())
    win._prior_loader.load = lambda *_a: None
    out.win = win

    def show():
        win.apply_ris_demographics(dict(out.demo))
        win._prior_loader.expected, win._prior_loader.exam = TARGET.case.key, TARGET.exam
        win._apply_prior(prior.lookup(*ASK, PACS, screen=True))
        win._assoc_checks[7].setChecked(True)
    out.show = show
    yield out
    win.close()


@pytest.mark.parametrize("lost", ["examDate", "patientId", "folder"])
def test_n06_case_that_cannot_be_named_is_asked_about(env, physician, monkeypatch, lost):
    publish(env)
    physician.show()
    real = physician.win._claim_ris
    if lost == "folder":
        monkeypatch.setattr(sync, "configured_folder", lambda: None)
        told = handoff_progress.NO_FOLDER
        demo = physician.demo
    else:
        demo, told = {**physician.demo, lost: "", "verifiedOrder": None}, handoff_progress.UNIDENTIFIED
    assert real(physician.win._prior_loader, None, demo) is False
    assert len(physician.asked) == 1 and told in physician.asked[0] and physician.writes == []


def test_n06_the_case_comes_from_ris_even_when_nothing_was_loaded(env, physician):
    """Editing PID or accession by hand empties the loader; the claim may not be skipped then."""
    pub = publish(env)
    store.add_receipt(env, pub.case, 1, "staging", store.new_op(), base=0)
    physician.show()
    physician.win._prior_loader.expected = physician.win._prior_loader.exam = ""
    physician.win._current_prior_case = None
    assert not physician.win.finish_and_submit()
    assert physician.writes == [] and "待確認" in physician.asked[0]
    assert store.latest(env, "read", pub.case).state == "reading"  # frozen


def test_n06_other_order_than_the_one_loaded_is_asked_about(env, physician):
    publish(env)
    physician.show()
    moved = {**DEMO, "accessionNo": OTHER.acc, "orderAccession": OTHER.acc, "screenAccession": OTHER.acc,
             "imageAccession": "", "patientId": OTHER.pid,
             "verifiedOrder": dict(pid=OTHER.pid, acc=OTHER.acc, exam=OTHER.exam, image="")}
    assert physician.win._claim_ris(physician.win._prior_loader, physician.win._current_prior_case, moved) is False
    assert handoff_progress.MOVED in physician.asked[0]


def test_n05_n06_submission_passes_the_fingerprint_of_this_case(env, physician):
    pub = publish(env, FOUND)
    port = Port()
    run(env, pub, port)
    store.record_side(env, pub.case, "B", prior=1, draft=1)
    physician.show()
    physician.win.finish_and_submit()
    assert physician.asked == [] and len(physician.writes) == 1
    assert physician.writes[0]["staged"] == (store.text_mark(port.orders[0].report.splitlines()),)
    assert store.latest(env, "read", pub.case).state == "sent"


@pytest.mark.parametrize("accept", [False, True])
def test_n08_declined_draft_is_never_recorded_as_used(env, physician, accept):
    v1 = publish(env, FOUND)
    store.record_side(env, v1.case, "B", prior=1, draft=1)
    physician.show()
    assert physician.win._current_prior_case[2] == 1
    publish(env, NEWER, previous=v1)
    seen = []

    def question(_result):
        seen.append(store.latest(env, "read", v1.case).draft_revision)
        return accept

    physician.win._confirm_apply_prior = question
    physician.win._apply_prior(prior.lookup(*ASK, PACS, screen=True))
    used = 2 if accept else 1
    assert seen == [1] and physician.win._current_prior_case == (v1.case.key, v1.case.exam, used)
    physician.win.finish_and_submit()
    last = store.latest(env, "read", v1.case)
    assert len(physician.writes) == 1 and (last.state, last.draft_revision) == ("sent", used)
    assert ("第 2 版" in status.case_state(env, v1.case).note) is not accept


@pytest.mark.parametrize("accept", [False, True])
def test_n08_same_rule_in_the_screening_dialog(env, accept):
    QApplication.instance() or QApplication([])
    handoff_role.set_role("doctor")
    v1 = publish(env, FOUND)
    store.record_side(env, v1.case, "B", prior=1, draft=1)
    dialog = ScreeningDialog("light", "Test", lambda _t: True, exam_date=TARGET.exam)
    dialog._handoff_recorder = handoff_progress.Recorder(run=lambda job: job())
    dialog._confirm_apply_prior = lambda _r: accept
    dialog.apply_prior(prior.lookup(*ASK))
    publish(env, NEWER, previous=v1)
    dialog.apply_prior(prior.lookup(*ASK))
    used = 2 if accept else 1
    assert dialog.current_prior_case == (v1.case.key, v1.case.exam, used)
    assert store.latest(env, "read", v1.case).draft_revision == used
    dialog.close()


def test_n08_draft_refused_from_the_start_counts_as_none(env, physician):
    """The physician had written already: reading is recorded before the question, without a version."""
    v1 = publish(env, FOUND)
    physician.win._report_manual_override = True
    seen = []
    physician.win._confirm_apply_prior = lambda _r: seen.append(store.latest(env, "read", v1.case).state) or False
    physician.win._prior_loader.expected, physician.win._prior_loader.exam = TARGET.case.key, TARGET.exam
    physician.win._apply_prior(prior.lookup(*ASK))
    assert seen == ["reading"] and physician.win._current_prior_case[2] == 0


# ------------------------------------------------------------------ N07: a write that is under way


def old_receipt(folder, case, revision, state, op, base, minutes):
    """Stored that long ago by the shared folder's clock, the only one that counts (M10)."""
    done = store.add_receipt(folder, case, revision, state, op, base=base)
    at = time.time() - minutes * 60
    os.utime(store._path(folder, "ris", case.key, done.revision), (at, at))
    return done


def test_n07_running_write_is_not_settled_by_another_computer(env):
    pub = publish(env)
    answers = []
    port = Port()

    def write(order):
        port.orders.append(order)
        answers.append(pipeline.mark_manual_saved(env, pub))
        handoff_role.set_role("doctor")
        answers.append(handoff_progress.claim(pub.case.key, pub.case.exam, 1))
        handoff_role.set_role("assistant")
        return pipeline.StageAnswer("staged")

    port.stage_once = write
    assert run(env, pub, port).state == "saved"
    assert answers[0].state == "refused" and "仍在進行" in answers[0].message and "待確認" in answers[1]
    assert [r.state for r in store.receipts(env, pub.case)] == ["staging", "saved"]


def test_n07_every_operation_needs_its_own_result(env):
    """Records of an older build may still have a "saved" of another operation after the write began."""
    pub = publish(env)
    op = store.new_op()
    store.add_receipt(env, pub.case, 1, "staging", op, base=0)
    store.add_receipt(env, pub.case, 1, "saved", store.new_op(), base=1, source="manual")
    assert "待確認" in status.unsettled(store.receipts(env, pub.case))
    assert status.case_state(env, pub.case).state == status.UNKNOWN
    port = Port()
    assert run(env, pub, port).state == "refused" and port.orders == []
    store.add_receipt(env, pub.case, 1, "saved", op, base=2)
    assert status.case_state(env, pub.case).state == status.SAVED
    assert status.unsettled(store.receipts(env, pub.case)) == ""


def test_n07_write_that_lost_its_receipt_can_be_settled_later(env):
    pub = publish(env)
    op = store.new_op()
    old_receipt(env, pub.case, 1, "staging", op, 0, 9)
    assert pipeline.mark_manual_saved(env, pub).state == "refused"
    other = publish(env, target=OTHER)
    old_receipt(env, other.case, 1, "staging", op, 0, 11)
    assert pipeline.mark_manual_saved(env, other).state == "saved"
    receipts = store.receipts(env, other.case)
    assert [(r.state, r.op == op) for r in receipts] == [("staging", True), ("unknown", True), ("saved", False)]
    assert status.unsettled(receipts) == "" and status.case_state(env, other.case).state == status.SAVED


def test_n07_mark_stops_when_a_write_starts_meanwhile(env, monkeypatch):
    pub = publish(env)
    real = store.receipts

    def late(folder, case, known=None):
        found = real(folder, case, known)
        monkeypatch.setattr(store, "receipts", real)
        store.add_receipt(folder, case, 1, "staging", store.new_op(), base=0)
        return found

    monkeypatch.setattr(store, "receipts", late)
    assert pipeline.mark_manual_saved(env, pub).state == "refused"
    assert [r.state for r in store.receipts(env, pub.case)] == ["staging"]


def test_m6_copy_and_mark_look_at_the_shared_state_first(env, window):
    copied = []
    win = window(Port(), auto=False)
    win._clipboard_writer = copied.append
    win._set_state("first")
    win._complete()
    assert win.session.ris_state[0] == status.READY_MANUAL
    store.add_receipt(env, TARGET.case, 1, "staging", store.new_op(), base=0)  # another computer
    win._copy_comparison()
    assert "勿再貼上" in win.status_label.text()
    win.session.ris_state = status.READY_MANUAL, ""  # as cached before
    asked = []
    win._confirm = lambda *_a: asked.append(1) or True
    win._mark_manual_saved()
    assert asked and "仍在進行" in win.status_label.text()


# ------------------------------------------------------------------ N10, M5


def test_n10_board_reads_the_real_export_format(tmp_path, monkeypatch):
    from test_worklist_preview import HEAD, Sheet
    from app.ui_handoff_board import load_local_worklist_map
    from bridge import prior_batch, worklist_preview
    sheet = Sheet(
        HEAD, ["", "20261219", TARGET.pid, TARGET.acc, "乳房攝影", "MG", "A1"],
        ["", "20261219", "", "MG-000009", "乳房攝影", "MG", "A1"])
    monkeypatch.setattr(worklist_preview, "rules_path", lambda: tmp_path / "none.json")
    monkeypatch.setattr(prior_batch, "read_sheet", lambda _path, use: use(sheet))
    assert load_local_worklist_map(tmp_path / "x.xls") == {TARGET.case.key: (TARGET.pid, TARGET.acc)}


@pytest.mark.parametrize("change", [None, {"port": 4002}, {"token": "t2"}])
def test_m5_formal_injection_stays_with_one_ris(monkeypatch, endpoint, change):
    used, guarded = [], []

    def request(cmd, timeout=4.0, *, endpoint=None, **_kw):
        used.append((cmd, endpoint))
        if cmd == "read_report" and change:
            write(**change)
        return {"ping": {"ok": True, "agentVersion": 16},
                "read_report": {"ok": True, "patientId": TARGET.pid, "accessionNo": TARGET.acc, "reportFound": True,
                                "reportPath": "x", "reportText": STAGED},
                "insert_text": {"ok": True}}[cmd]

    write = endpoint
    monkeypatch.setattr(ris, "_request", request)
    monkeypatch.setattr(ris, "AGENT_PROCESS_GUARD", lambda port: guarded.append(port) or "")
    result = ris.inject_mammo_report(FORMAL, TARGET.pid, staged=MARK)
    commands = ["ping", "read_report"] + ([] if change else ["insert_text"])
    assert [cmd for cmd, _ in used][:3] == commands
    assert {where for _, where in used} == {(4001, "t1")} and guarded == [4001]
    if change:
        assert not result.ok and result.error == "RIS_INSTANCE_CHANGED" and "重新啟動" in result.message
