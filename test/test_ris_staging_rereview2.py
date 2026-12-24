"""第三次複審 M01–M10 的回歸測試。全部使用虛構資料，不連線 RIS。"""
from __future__ import annotations

import os
import time

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from test_ris_staging import (  # noqa: F401  (fixtures)
    ASKED, FORMAL_COMPARISON, FOUND, MARKERS, ORDER, PACS_CASE, TARGET, WHO, WITH_PACS, Port, endpoint, env,
    local_record, mark, publish, row, run, window)
from test_ris_staging_rereview import (  # noqa: F401  (fixtures)
    ASK, DEMO, NEWER, PACS, STAGED, physician, read, session_with)

from app import config as rp_config, handoff_progress
from app.report_generator import density_line, report_header, screening_report, staged_report
from app.ui_benign import ScreeningDialog
from app.ui_main_window import RightPcMainWindow
from bridge import (
    assistant_session as session_mod, handoff_pipeline as pipeline, handoff_role, handoff_store as store,
    mammo_ris_inject as ris, prior_comparison as prior, prior_review as review, prior_sync as sync, ris_follow)

OLDER = sync.Result("found", (sync.Prior("2022-02-02", "external", "image_only"),))
FORMAL = report_header(ORDER, "B", FORMAL_COMPARISON, "b") + "\n> Left breast: synthetic finding."
FINDING = "> Synthetic finding typed by the physician in RIS."
NO_DENSITY_NO_COMPARISON = "\n".join(
    line for line in STAGED.split("\n") if "density" not in line and "omparison" not in line and "2024/05/01" not in line)


def ris_with(monkeypatch, text, *, pid=TARGET.pid, acc=TARGET.acc):
    """A RIS whose Exam holds `text`; returns the commands and what was written."""
    calls = []

    def request(cmd, timeout=4.0, **kw):
        calls.append((cmd, kw.get("text")))
        return {"ping": {"ok": True, "agentVersion": 16},
                "read_report": {"ok": True, "patientId": pid, "accessionNo": acc, "reportFound": True,
                                "reportPath": "x", "reportText": text}}.get(cmd, {"ok": True})

    monkeypatch.setattr(ris, "_request", request)
    return calls


# ------------------------------------------------------------------ M01, M07: is it still the staged text?

EDITS = [
    NO_DENSITY_NO_COMPARISON + "\n" + FINDING,
    STAGED.replace(density_line("B"), "> Breast composition categories: c - dense.") + "\n" + FINDING,
    MARKERS + "\n" + FINDING,
    MARKERS.split("\n")[0] + "\n" + FINDING,
]


@pytest.mark.parametrize("marks", [mark(STAGED), (store.UNKNOWN_TEXT,)])
@pytest.mark.parametrize("edited", EDITS)
def test_m01_text_typed_into_a_known_staged_case_is_never_dropped(monkeypatch, endpoint, edited, marks):
    assert "density" not in NO_DENSITY_NO_COMPARISON
    calls = ris_with(monkeypatch, edited)
    result = ris.inject_mammo_report(FORMAL, TARGET.pid, staged=marks)
    assert result.error == "STAGED_TEXT_EDITED" and "insert_text" not in [cmd for cmd, _text in calls]
    shown = result.to_dict()
    assert shown["stagedEdited"] is True and FINDING in shown["removedLines"]


def test_m01_unchanged_staged_text_is_still_replaced_whole(monkeypatch, endpoint):
    for formal in (FORMAL, *(screening_report("B", "> Benign." * (kind == "2"), "", order_name=ORDER, density="d")
                             for kind in "12")):
        calls = ris_with(monkeypatch, STAGED)
        assert ris.inject_mammo_report(formal, TARGET.pid, staged=mark(STAGED)).ok
        assert [text for cmd, text in calls if cmd == "insert_text"] == [formal]


@pytest.mark.parametrize("before, after", [
    ("bilateral breasts", "left breast"), ("2024/05/01", "2024/05/02"),
    ("BI-RADS category 2", "BI-RADS category 1"), ("BI-RADS category 2", "外院片"),
    (density_line("B"), density_line("B", "a")),
])
def test_m07_valid_choices_made_in_ris_ask_without_a_fingerprint(before, after):
    assert before in STAGED
    edited = STAGED.replace(before, after)
    for marks in ((), (store.UNKNOWN_TEXT,), mark(STAGED)):
        assert ris.replace_mammo_boilerplate(edited, FORMAL, marks)[:2] == ASKED


def test_m07_right_changed_to_left_asks():
    right = staged_report(ORDER, "R", pipeline.stage_comparison(FOUND))
    left = staged_report(ORDER, "L", pipeline.stage_comparison(FOUND))
    for marks in ((), mark(right)):
        assert ris.replace_mammo_boilerplate(left, FORMAL, marks)[:2] == ASKED


def test_m07_unreadable_records_never_look_like_nothing_was_staged(env, monkeypatch):
    pub = publish(env)
    claimed = (pub.case.key, pub.case.exam, 1)
    assert handoff_progress.staged_texts(claimed) == ()  # read, and nothing was staged
    with monkeypatch.context() as m:
        m.setattr(store, "receipts", lambda *_a, **_k: (_ for _ in ()).throw(OSError()))
        assert handoff_progress.staged_texts(claimed) == (store.UNKNOWN_TEXT,)
    with monkeypatch.context() as m:
        m.setattr(store, "receipts", lambda *_a, **_k: time.sleep(1) or [])
        assert handoff_progress.staged_texts(claimed, timeout=0.05) == (store.UNKNOWN_TEXT,)
    monkeypatch.setattr(sync, "configured_folder", lambda: None)  # another PC may still have staged it
    assert handoff_progress.staged_texts(claimed) == handoff_progress.staged_texts(None) == (store.UNKNOWN_TEXT,)


# ------------------------------------------------------------------ M08: what the chosen replacement does


def test_m08_chosen_replacement_leaves_no_staged_comparison(monkeypatch, endpoint):
    note = "Clinical history: synthetic"
    edited = note + "\n" + STAGED.replace(density_line("B"), "> Breast composition categories: b - scattered.") + (
        "\n" + FINDING)
    formal = "> Left breast: synthetic finding."  # no opening, comparison or density of its own
    calls = ris_with(monkeypatch, edited)
    shown = ris.inject_mammo_report(formal, TARGET.pid, staged=mark(STAGED)).to_dict()
    # Said beforehand, line by line, and exactly what happens then.
    assert shown["keptLines"] == [note]
    assert FINDING in shown["removedLines"] and any("2024/05/01" in line for line in shown["removedLines"])
    text = RightPcMainWindow._staged_edit_text(shown)
    kept, removed = text.split("移除的文字")
    assert note in kept and FINDING in removed and "2024/05/01" in removed
    assert ris.inject_mammo_report(formal, TARGET.pid, mode="replace_staged", staged=mark(STAGED),
                                   expected_existing_hash=shown["existingHash"]).ok
    assert [text for cmd, text in calls if cmd == "insert_text"] == [note + "\n" + formal]


def test_m08_reworded_density_is_kept_and_shown_as_kept():
    typed = "> Breast density: B - synthetic wording by the physician."
    edited = STAGED.replace(density_line("B"), typed)
    kept, removed = ris.staged_edit_lines(edited)
    assert kept == [typed] and typed not in removed
    assert ris.replace_from_line1(edited, FORMAL, staged=True) == typed + "\n" + FORMAL


@pytest.mark.parametrize("edited, label, mode", [
    (True, "移除暫存範本", "replace_staged"), (False, "從第一句", "replace_from_line1"), (True, "整欄取代", "replace_all"),
    (True, "取消", None)])
def test_m08_dialog_lists_the_lines_and_returns_the_matching_mode(physician, monkeypatch, edited, label, mode):
    shown = []

    def exec_(box):
        shown.append(box.text())
        shown.append(next(b for b in box.buttons() if b.text().startswith(label)))

    monkeypatch.setattr(QMessageBox, "exec", exec_)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda _box: shown[-1])
    answer = physician.win._prompt_anchor_not_found(dict(
        hasLine1=True, existingLen=500, stagedEdited=edited, keptLines=["<b>kept"], removedLines=["gone"]))
    assert answer == mode and ("<b>kept" in shown[0] and "gone" in shown[0]) is edited


# ------------------------------------------------------------------ M02, M06: one decision per newer version


def test_m02_correction_is_shown_and_never_overwritten_by_a_second_click(env, tmp_path):
    first = sync.publish(env, sync.Snapshot(PACS_CASE), FOUND, assistant=WHO)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    assert session.work.result().priors == FOUND.priors
    sync.publish(env, first, NEWER, assistant=WHO)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert session.work.result().priors == NEWER.priors and not session.work.dirty
    assert session.complete(WHO).result.priors == NEWER.priors
    assert sync.read(env, TARGET.case).result.priors == NEWER.priors


@pytest.mark.parametrize("keep", [False, True])
def test_m02_edits_need_a_decision_about_the_correction(env, tmp_path, keep):
    first = sync.publish(env, sync.Snapshot(PACS_CASE), FOUND, assistant=WHO)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_reference(note="synthetic")
    sync.publish(env, first, NEWER, assistant=WHO)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    for _ in range(2):  # clicking again changes nothing
        with pytest.raises(ValueError):
            session.complete(WHO)
    assert store.read_draft(env, TARGET.case) is None and sync.read(env, TARGET.case).result is None
    assert any("2025-01-02" in line and "2024-05-01" in line for line in session.difference())
    if keep:
        session.keep_edits()
        assert session.complete(WHO).result.priors == FOUND.priors
    else:
        session.discard()
        assert session.work.result().priors == NEWER.priors and session.work.reference == store.Reference()


def test_m02_decision_is_only_about_what_was_shown(env, tmp_path):
    first = sync.publish(env, sync.Snapshot(PACS_CASE), FOUND, assistant=WHO)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_reference(note="synthetic")
    second = sync.publish(env, first, NEWER, assistant=WHO)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    shown = session.work.newer
    session._look_again("again: ")  # refreshed while the question was open
    with pytest.raises(ValueError):
        session.keep_edits(shown)
    session.keep_edits(session.work.newer)
    sync.publish(env, second, OLDER, assistant=WHO)  # and yet another one after the decision
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert store.read_draft(env, TARGET.case) is None


def test_m02_correction_between_the_check_and_the_link(env, tmp_path, monkeypatch):
    first = sync.publish(env, sync.Snapshot(PACS_CASE), FOUND, assistant=WHO)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    real = store.link

    def late(*args):
        real(*args)
        monkeypatch.setattr(store, "link", real)
        sync.publish(env, first, NEWER, assistant=WHO)

    monkeypatch.setattr(store, "link", late)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert store.read_draft(env, TARGET.case) is None


def test_m06_edited_case_and_new_batch_twice_complete(env, tmp_path):
    session, folder = session_with(env, tmp_path, local_record(created="2026-12-19T08:00:00"))
    session.on_reading(read(TARGET))
    session.set_state("first")
    review.save(local_record(images=(2, 0), created="2026-12-19T09:00:00"), folder)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    for _ in range(2):
        with pytest.raises(ValueError):
            session.complete(WHO)
    assert store.read_draft(env, TARGET.case) is None and list(env.glob("ms-side-*")) == []
    assert [r.status for r in review.load_all(folder)] != ["published"]
    session.save_local()  # neither does a detour over this PC's own store
    session.open(TARGET)
    assert session.work.newer is not None and session.blocked()


def test_m06_edits_kept_on_this_pc_are_compared_with_what_came_since(env, tmp_path):
    session, _folder = session_with(env, tmp_path, local_record())
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.save_local()
    session.open(TARGET)
    assert session.work.newer is None and not session.blocked()  # nothing changed: no extra question
    publish(env, NEWER)
    session.open(TARGET)
    assert session.work.result().state == "first" and session.blocked()
    assert session_mod.SAVED_OLD in session.message


def test_m06_case_opened_without_the_shared_folder_is_compared_first(env, tmp_path):
    publish(env, NEWER)
    online = [None]
    session, _folder = session_with(env, tmp_path, local_record())
    session.shared = lambda: online[0]
    session.on_reading(read(TARGET))
    session.set_state("first")
    online[0] = env
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert session.blocked() and store.read_draft(env, TARGET.case).result.priors == NEWER.priors


def test_m06_window_offers_the_decision(env, window, monkeypatch):
    win = window(Port(), auto=False)
    assert not win.btn_keep.isVisibleTo(win)
    win._set_state("first")
    publish(env, NEWER)
    win._complete()
    assert win.btn_keep.isVisibleTo(win) and store.read_draft(env, TARGET.case).draft.revision == 1
    asked = []
    win._confirm = lambda _title, text: asked.append(text) or len(asked) > 1
    win._keep_edits()
    assert win.session.work.newer is not None and "2025-01-02" in asked[0]
    win._keep_edits()
    assert win.session.work.newer is None and not win.btn_keep.isVisibleTo(win)
    win._complete()
    assert store.read_draft(env, TARGET.case).result.state == "first"


# ------------------------------------------------------------------ M03: evidence belongs to one version


def evidence(env):
    return sorted((p.name, p.read_bytes()) for p in env.glob("ms-side-*"))


def published_with(env, result, side, batch, previous=None):
    return pipeline.publish(
        env, pipeline.prepare(TARGET, result, store.Reference()), assistant=WHO,
        prior_base=previous.prior if previous else sync.Snapshot(TARGET.case),
        draft_base=previous.draft.revision if previous else 0, imaged=side, batch=batch)


def test_m03_refused_publications_leave_the_evidence_alone(env, tmp_path):
    published_with(env, sync.Result("first"), "B", "2026-12-19T09:00:00")
    before = evidence(env)
    assert len(before) == 1 and prior.lookup(*ASK).imaged_side == "B"
    with pytest.raises(sync.Conflict):  # a stale draft
        published_with(env, FOUND, "R", "2026-12-19T10:00:00")
    record = local_record(images=(2, 0), created="2026-12-19T10:00:00")
    folder = tmp_path / "review"
    review.save(record, folder)
    with pytest.raises(sync.Conflict):  # a stale review window
        review.publish(record, env, overwrite=True, folder=folder, assistant=WHO, expected=sync.Snapshot(TARGET.case))
    assert evidence(env) == before and prior.lookup(*ASK).imaged_side == "B"


def test_m03_evidence_of_another_version_is_not_used(env):
    v1 = published_with(env, FOUND, "B", "2026-12-19T09:00:00")
    store.record_side(env, TARGET.case, "B", prior=2, draft=2, batch="2026-12-19T09:00:00")  # no such version yet
    newer = sync.publish(env, v1.prior, NEWER, assistant=WHO)
    assert newer.revision == 2 and prior.lookup(*ASK).imaged_side == "B"  # draft 1 still names prior 1
    store.publish_draft(env, TARGET.case, prior_base=newer, draft_base=1, result=NEWER,
                        reference=store.Reference(), assistant=WHO)
    assert store.read_side(env, TARGET.case, 2, 1) is None and store.read_side(env, TARGET.case, 1, 2) is None


def test_m03_older_batch_does_not_win(env):
    v1 = published_with(env, sync.Result("first"), "R", "2026-12-19T09:00:00")
    v2 = published_with(env, FOUND, "B", "2026-12-19T08:00:00", v1)  # another PC with yesterday's export
    side = store.read_side(env, TARGET.case, v2.prior.revision, v2.draft.revision)
    assert (side.side, side.batch) == ("R", "2026-12-19T09:00:00")
    v3 = published_with(env, NEWER, None, "", v2)  # and one without any query
    assert store.read_side(env, TARGET.case, v3.prior.revision, v3.draft.revision).side == "R"
    v4 = published_with(env, FOUND, "", "2026-12-19T10:00:00", v3)  # a newer one that is unclear does
    assert store.read_side(env, TARGET.case, v4.prior.revision, v4.draft.revision).side == ""


def test_m03_evidence_from_before_the_version_binding_proves_nothing(env):
    v1 = published_with(env, sync.Result("first"), "B", "2026-12-19T09:00:00")
    path, = env.glob("ms-side-*")
    stored = path.read_bytes()
    # 2 had the batch time of each computer's own clock, 3 the end of the whole batch.
    for schema in (b"1", b"2", b"3"):
        path.write_bytes(stored.replace(b'"schema":4', b'"schema":' + schema))
        assert store.read_side(env, v1.case, 1, 1) is None and prior.lookup(*ASK).imaged_side == ""


# ------------------------------------------------------------------ M04: a side filled in from an older draft


def test_m04_rules_for_the_side():
    settle, found = prior.settle_side, lambda side, **kw: prior.Lookup("x", imaged_side=side, **kw)
    assert settle("", False, found("B")) == ("B", True, "")
    assert settle("B", True, found("B")) == ("B", True, "")
    assert settle("B", True, found("")) == ("", False, prior.SIDE_CLEARED)
    side, auto, note = settle("B", True, found("R"))
    assert (side, auto) == ("R", True) and "右側" in note
    side, auto, note = settle("L", False, found("R"))  # the physician's own choice
    assert (side, auto) == ("L", False) and "右側" in note
    assert settle("L", False, found("")) == ("L", False, "")
    # A draft that was declined gives nothing, and the old one no longer proves its side either.
    assert settle("B", True, found("R"), declined=True) == ("", False, prior.SIDE_CLEARED)
    assert settle("", False, found("R"), declined=True) == ("", False, "")
    assert settle("B", True, found("", unread=True)) == ("B", True, "")  # no answer is no news


def drive(kind, env, physician):
    """(apply the present lookup, side shown, choose a side as the physician) of one of the two windows."""
    if kind == "main":
        win = physician.win
        win._confirm_apply_prior = lambda _r: True
        win.apply_ris_demographics(dict(DEMO))
        win._prior_loader.expected, win._prior_loader.exam = TARGET.case.key, TARGET.exam

        def choose(side):
            win._exam_side.setCurrentIndex(win._exam_side.findData(side))
            win._exam_side.activated.emit(win._exam_side.currentIndex())

        def shown():
            assert win._imaged_side == win._exam_side.currentData()
            return win._exam_side.currentData(), win._prior_note.text()

        return lambda: win._apply_prior(prior.lookup(*ASK, PACS, screen=True)), shown, choose, lambda: None
    dialog = ScreeningDialog("light", "Test", lambda _t: True, exam_date=TARGET.exam)
    dialog._handoff_recorder = handoff_progress.Recorder(run=lambda _job: None)
    dialog._confirm_apply_prior = lambda _r: True
    return (lambda: dialog.apply_prior(prior.lookup(*ASK)), lambda: (dialog.side.currentData(), dialog.prior_status.text()),
            lambda side: dialog.side.setCurrentIndex(dialog.side.findData(side)), dialog.close)


@pytest.mark.parametrize("kind", ["main", "screening"])
def test_m04_newer_draft_with_a_conflicting_side_clears_the_old_one(env, physician, kind):
    apply, shown, choose, close = drive(kind, env, physician)
    v1 = published_with(env, FOUND, "B", "2026-12-19T09:00:00")
    apply()
    assert shown()[0] == "B"
    v2 = published_with(env, NEWER, "R", "2026-12-19T10:00:00", v1)  # no mastectomy in the draft: a conflict
    apply()
    side, note = shown()
    assert not side and prior.SIDE_CLEARED in note
    choose("L")
    published_with(env, FOUND, "B", "2026-12-19T11:00:00", v2)
    apply()
    side, note = shown()
    assert side == "L" and prior.SIDE_KEPT in note
    close()


@pytest.mark.parametrize("kind", ["main", "screening"])
def test_m04_side_evidence_alone_is_looked_at_again(env, physician, kind):
    """The same draft is not applied twice, its side still is checked every time."""
    apply, shown, _choose, close = drive(kind, env, physician)
    pub = published_with(env, FOUND, "B", "2026-12-19T09:00:00")
    apply()
    assert shown()[0] == "B"
    store.record_side(env, pub.case, "R", prior=1, draft=1, batch="2026-12-19T10:00:00")
    apply()
    side, note = shown()
    assert not side and prior.SIDE_CLEARED in note
    close()


def test_m04_newer_history_with_other_images_makes_the_side_unclear(env):
    pub = published_with(env, FOUND, "B", "2026-12-19T09:00:00")
    newer = sync.publish(env, pub.prior, NEWER, assistant=WHO)
    store.record_side(env, pub.case, "R", prior=newer.revision, batch="2026-12-19T10:00:00")
    found = prior.lookup(*ASK)
    assert found.imaged_side == "" and prior.SIDE_CONFLICT in found.message


# ------------------------------------------------------------------ M05: RIS takes the PACS accession back


def test_m05_withdrawn_pair_takes_its_images_along(env, tmp_path):
    readings = []
    follower = ris_follow.Follower.__new__(ris_follow.Follower)
    follower.seq, follower.last, follower.stable, follower.deliver = 1, None, None, readings.append
    for reading in (read(WITH_PACS), read(WITH_PACS), read(TARGET), read(TARGET)):
        follower._done(1, reading)
    assert [r.target.image for r in readings] == [PACS, ""]
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(readings[0])
    session.set_state("first")
    session.complete(WHO)
    assert session.work.imaged == "B"
    session.on_reading(readings[1])
    assert session.work.imaged == "" and session.work.target.image == ""
    port = Port(reply=row(accessionNo=TARGET.acc, imageAccessNo=""))
    assert session.stage(port, auto=True).state != "saved" and port.orders == []


def test_m05_edited_case_has_to_look_again_when_the_pair_is_withdrawn(env, tmp_path):
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_state("first")
    session.on_reading(read(TARGET))
    assert session_mod.PAIR_LOST in session.message and session.blocked()
    with pytest.raises(ValueError):
        session.complete(WHO)
    session.keep_edits()
    assert session.work.imaged == "" and session.work.result().state == "first"


def test_m05_pair_withdrawn_right_before_the_write(env):
    pub = publish(env, target=WITH_PACS)
    port = Port(reply=row(accessionNo=TARGET.acc, imageAccessNo=""))
    out = pipeline.verify_and_stage(env, pub, WITH_PACS, port, auto=True, imaged="B")
    assert out.state == "refused" and "不再提供" in out.message and port.orders == []
    assert store.receipts(env, pub.case) == []
    port = Port()  # unchanged, it is written as before
    assert pipeline.verify_and_stage(env, pub, WITH_PACS, port, auto=True, imaged="B").state == "saved"


# ------------------------------------------------------------------ M09: the case that is claimed and written


def demographics(monkeypatch, **changes):
    reply = row(**changes)
    monkeypatch.setattr(ris, "_request", lambda cmd, *_a, **_kw: (
        {"ok": True, "agentVersion": 16} if cmd == "ping" else reply))
    return {**ris.read_ris_patient_demographics(), "doctorName": rp_config.DEFAULT_RADIOLOGIST}


OTHER_ROW = dict(accessionNo="Mg-0009", rawAccessNo="Mg-0009", imageAccessNo="")


def test_m09_row_of_the_patients_other_order_is_no_proof(env, monkeypatch, endpoint):
    demo = demographics(monkeypatch, **OTHER_ROW)
    assert demo["ok"] and demo["patientId"] == TARGET.pid and demo["accessionNo"] == "Mg-0009"
    assert demo["verifiedOrder"] is None and demo["orderAccession"] == "" and demo["orderName"] == ""
    assert handoff_progress.ris_case(demo) is None
    assert not prior.lookup(TARGET.pid, ris.order_accession(demo), TARGET.exam).block
    # A raw accession that disagrees is enough; so is a missing day.
    assert demographics(monkeypatch, rawAccessNo="Mg-0009")["verifiedOrder"] is None
    assert demographics(monkeypatch, examDate="")["verifiedOrder"] is None
    good = demographics(monkeypatch)
    assert good["verifiedOrder"] == dict(pid=TARGET.pid, acc=TARGET.acc, exam=TARGET.exam, image=PACS)
    assert handoff_progress.ris_case(good) == TARGET.case


@pytest.mark.parametrize("missing", [{}, {"verifiedOrder": None}, {"verifiedOrder": {"pid": TARGET.pid}},
                                     {"verifiedOrder": "x"}])
def test_m09_without_proof_there_is_no_case(missing):
    demo = {k: v for k, v in DEMO.items() if k != "verifiedOrder"}
    assert handoff_progress.ris_case({**demo, **missing}) is None


@pytest.mark.parametrize("agree", [False, True])
def test_m09_nothing_is_claimed_or_written_for_the_other_order(env, physician, monkeypatch, endpoint, agree):
    """Same patient, screen A, row B, nothing loaded: never register B, and never write the form of A."""
    physician.show()
    physician.win._prior_loader.expected = physician.win._prior_loader.exam = ""
    physician.win._current_prior_case = None
    physician.demo = demographics(monkeypatch, **OTHER_ROW)
    assert not physician.win.finish_and_submit() and physician.asked == []  # the order name went blank: check again
    if agree:
        physician.answer = QMessageBox.StandardButton.Yes
    told = []
    physician.win._set_status = lambda text, _tone="": told.append(text)
    # The form is known to be about A (Q04). That is no question any more, so agreeing changes nothing.
    assert not physician.win.finish_and_submit()
    assert physician.asked == [] and physician.writes == [] and "重新同步" in told[-1]
    assert list(env.glob("ms-read-*")) == []


@pytest.mark.parametrize("typed", ["", PACS, TARGET.acc])
def test_m09_the_write_is_bound_to_the_claimed_order(env, physician, typed):
    publish(env)
    physician.show()
    physician.win._acc_field.setText(typed)
    if not physician.win.finish_and_submit():  # stopped once when the order name has to be checked again
        physician.win.finish_and_submit()
    assert [kw["expected_accession"] for kw in physician.writes] == [TARGET.acc]


# ------------------------------------------------------------------ M10: whose clock


def test_m10_other_clock_cannot_end_a_running_write(env, monkeypatch):
    """The stamps inside the receipts come from another PC and may be off by any amount."""
    for minutes in (-11, 11):
        target = ris_follow.Target(TARGET.pid, f"Mg-1{minutes % 100:03}", TARGET.exam)
        pub = publish(env, target=target)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + minutes * 60))
        with monkeypatch.context() as m:
            m.setattr(store, "_now", lambda: stamp)
            store.add_receipt(env, pub.case, 1, "staging", store.new_op(), base=0)
        out = pipeline.mark_manual_saved(env, pub)
        assert out.state == "refused" and "仍在進行" in out.message
        # And only the age on the shared folder counts.
        path = store._path(env, "ris", pub.case.key, 1)
        old = time.time() - 11 * 60
        os.utime(path, (old, old))
        assert pipeline.mark_manual_saved(env, pub).state == "saved"


def test_m10_no_answer_about_the_time_ends_nothing(env, monkeypatch):
    pub = publish(env)
    store.add_receipt(env, pub.case, 1, "staging", store.new_op(), base=0)
    monkeypatch.setattr(store, "shared_now", lambda _folder: (_ for _ in ()).throw(OSError()))
    assert pipeline.mark_manual_saved(env, pub).state == "refused"
    assert [r.state for r in store.receipts(env, pub.case)] == ["staging"]


def test_m10_reading_the_shared_clock_leaves_nothing_behind(env):
    assert abs(store.shared_now(env) - time.time()) < 5 and list(env.iterdir()) == []
