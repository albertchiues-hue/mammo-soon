"""第五次複審 Q01–Q09、同類路徑與「同一檢單號只有一個檢查日」的回歸測試。全部使用虛構資料，不連線 RIS。"""
from __future__ import annotations

import io
import itertools
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from test_ris_staging import (  # noqa: F401  (fixtures)
    ASKED, FORMAL_COMPARISON, FOUND, MARKERS, ORDER, PACS_CASE, TARGET, WHO, WITH_PACS, Port, endpoint, env,
    local_record, mark, publish, row, run, window)
from test_ris_staging_agent import TEMPLATE
from test_ris_staging_rereview import (  # noqa: F401  (fixtures)
    ASK, DEMO, NEWER, PACS, STAGED, physician, read, session_with)
from test_ris_staging_rereview2 import FINDING, FORMAL, OTHER_ROW, demographics, drive, published_with, ris_with
from test_ris_staging_rereview3 import corrected, exact_ris, other_demo

from app import config as rp_config, handoff_progress
from app.report_generator import density_line
from bridge import (
    assistant_session as session_mod, exam_day, handoff_pipeline as pipeline, handoff_status as status,
    handoff_store as store, mammo_ris_inject as ris, prior_batch as batch, prior_comparison as prior,
    prior_review as review, prior_sync as sync, ris_follow)

T = "2026-12-19T{:02}:00:00".format
OTHER_DAY = ris_follow.Target(TARGET.pid, TARGET.acc, "2026-12-18")
UNMARKED = ((), (store.UNKNOWN_TEXT,))


def names(env):
    return sorted(p.name for p in env.iterdir())


def saved_basis(tmp_path):
    path, = (tmp_path / "local").glob("work-*.json")
    doc = json.loads(path.read_text(encoding="utf-8"))
    return {k: doc[k] for k in ("prior_base", "draft_base", "alias_base", "batch")}


# ------------------------------------------------------------------ Q01: edits and what they were made on


@pytest.mark.parametrize("saves", [1, 3])
@pytest.mark.parametrize("edit", [False, True])
def test_q01_alias_only_edits_survive_no_shortcut_after_an_offline_restart(env, tmp_path, saves, edit):
    """alias-only -> save -> offline reopen -> online, pair withdrawn -> complete."""
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(WITH_PACS))
    session.set_reference(note="synthetic note")
    session.save_local()
    basis = saved_basis(tmp_path)
    assert basis == {"prior_base": 0, "draft_base": 0, "alias_base": 1, "batch": ""}
    before = names(env)
    shared = [None]
    session, _folder = session_with(env, tmp_path)  # restarted without the shared folder
    session.shared = lambda: shared[0]
    for _ in range(saves):
        session.on_reading(read(WITH_PACS))
        if edit:
            session.set_reference(note="synthetic note 2")
        session.save_local()
        assert saved_basis(tmp_path) == basis
    shared[0] = env  # back, and never opened again: the pair is withdrawn right away
    session.on_reading(read(TARGET))
    assert session.work.newer is not None and session.blocked()
    with pytest.raises(ValueError):
        session.complete(WHO)
    session.save_local()
    assert saved_basis(tmp_path) == basis and names(env) == before
    session.keep_edits(session.work.newer)  # an explicit answer, and nothing of the alias goes along
    session.complete(WHO)
    assert store.listing(env).links == set() and store.waiting(env, PACS_CASE, TARGET.case).result == FOUND


@pytest.mark.parametrize("moment", ["pair stays", "alias corrected", "own result", "batch"])
def test_q01_every_way_back_online_goes_through_the_comparison(env, tmp_path, moment):
    """The same edits and restart; what changed meanwhile is something else each time."""
    corrected(env, FOUND, PACS_CASE)
    session, folder = session_with(env, tmp_path)
    session.on_reading(read(WITH_PACS))
    session.set_reference(note="synthetic note")
    session.save_local()
    shared = [None]
    session, folder = session_with(env, tmp_path)
    session.shared = lambda: shared[0]
    session.on_reading(read(WITH_PACS))
    if moment == "alias corrected":
        corrected(env, NEWER, PACS_CASE)
    elif moment == "own result":
        corrected(env, NEWER)
    elif moment == "batch":
        review.save(local_record(created=T(9)), folder)
    shared[0] = env
    before = names(env)
    if moment == "pair stays":
        assert session.complete(WHO).result == FOUND  # exactly what the edits rest on: no question
        return
    with pytest.raises(ValueError):
        session.complete(WHO)
    assert names(env) == before and session.work.newer is not None


def test_q01_same_number_under_another_accession_is_not_the_same_basis(env, tmp_path):
    """Revision 1 under the PACS accession and revision 1 under the order's own, other content."""
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(WITH_PACS))
    session.set_reference(note="synthetic note")
    session.save_local()
    # Damage only the numbers: the content still tells the two apart.
    path, = (tmp_path / "local").glob("work-*.json")
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.update(prior_base=1, alias_base=0)
    path.write_text(json.dumps(doc), encoding="utf-8")
    corrected(env, NEWER)
    session.open(TARGET)
    assert session.work.newer is not None and session.blocked()


def test_q01_edits_of_an_older_program_without_a_content_mark_are_compared(env, tmp_path):
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.save_local()
    path, = (tmp_path / "local").glob("work-*.json")
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.pop("seen", None)
    path.write_text(json.dumps(doc), encoding="utf-8")
    session.open(TARGET)
    assert session.work.newer is not None and session.work.result().state == "first"


def test_q01_publishing_itself_refuses_content_of_a_withdrawn_pair(env):
    seen = corrected(env, FOUND, PACS_CASE)
    before = names(env)
    with pytest.raises(sync.Conflict):
        pipeline.publish(env, pipeline.prepare(TARGET, FOUND, store.Reference()), prior_base=sync.Snapshot(TARGET.case),
                         draft_base=0, assistant=WHO, alias_base=seen)
    assert names(env) == before


def test_q01_completing_twice_after_a_hand_over_is_no_conflict(env, tmp_path):
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(WITH_PACS))
    session.complete(WHO)
    session.set_reference(note="synthetic note")
    session.save_local()
    session.open(WITH_PACS)
    assert session.work.newer is None
    assert session.complete(WHO).draft.revision == 2


# ------------------------------------------------------------------ Q02: the physician gets every correction


@pytest.mark.parametrize("kind", ["main", "screening"])
def test_q02_same_revision_under_the_other_accession_is_offered(env, physician, monkeypatch, kind):
    corrected(env, FOUND, PACS_CASE)
    store.link(env, PACS_CASE, TARGET.case)
    _apply, _shown, _choose, close = drive(kind, env, physician)
    if kind == "main":
        view, apply = physician.win, physician.win._apply_prior
        text = lambda: view._comparison  # noqa: E731
    else:
        from app.ui_benign import ScreeningDialog
        view = ScreeningDialog("light", "Test", lambda _t: True, exam_date=TARGET.exam)
        view._handoff_recorder = handoff_progress.Recorder(run=lambda _job: None)
        apply, text = view.apply_prior, lambda: view.comparison
    asked, answer = [], [True]
    view._confirm_apply_prior = lambda result: asked.append(result) or answer[0]
    first = prior.lookup(*ASK, PACS, screen=True)
    apply(first)
    assert "2024/05/01" in text() and asked == []
    corrected(env, NEWER)  # the order's own revision 1, e.g. from the review window
    store.record_moved(env, store.waiting(env, PACS_CASE, TARGET.case), TARGET.case)
    second = prior.lookup(*ASK, PACS, screen=True)
    assert (first.case_key, first.prior_revision) == (second.case_key, second.prior_revision)
    apply(second)
    assert len(asked) == 1 and "2025/01/02" in text()
    apply(prior.lookup(*ASK, PACS, screen=True))
    assert len(asked) == 1  # the same version again is still no question
    close()
    if kind == "screening":
        view.close()


def test_q02_result_that_is_gone_is_said_and_never_kept_in_silence(env, physician):
    """The pair is withdrawn after its result was applied: nothing supports the comparison any more."""
    corrected(env, FOUND, PACS_CASE)
    win = physician.win
    win.apply_ris_demographics(dict(DEMO))
    win._apply_prior(prior.lookup(*ASK, PACS, screen=True))
    assert "2024/05/01" in win._comparison
    win._apply_prior(prior.lookup(*ASK, screen=True))
    assert prior.UNSUPPORTED in win._prior_note.text() and "2024/05/01" in win._comparison
    win._apply_prior(prior.Lookup("x", case_key=TARGET.case.key, unread=True))  # no answer is no news
    assert prior.UNSUPPORTED not in win._prior_note.text()


# ------------------------------------------------------------------ Q03: what may go without a question

OLD = "> Breast composition categories: {} - {}".format
OLD_C = OLD("c", "the breast is heterogeneously dense, which may obscure small masses.")


@pytest.mark.parametrize("line", [
    OLD("c", "dense with a new left focal asymmetry."), OLD("c", "dense."),
    OLD_C, OLD("d", "the breast is extremely dense, which lowers the sensitivity of mammography."),
    OLD_C.replace("small masses", "small masses, new left asymmetry"), OLD("b", "a new synthetic finding."),
])
@pytest.mark.parametrize("rest", ["", "Clinical history: synthetic\n", TEMPLATE.split(MARKERS)[0]])
def test_q03_old_density_line_never_goes_without_a_question(line, rest):
    """FORMAL has category B, so none of these lines is said again in it."""
    text = f"{rest}{line}\n{MARKERS}"
    for marks in (*UNMARKED, mark(STAGED)):
        assert ris.replace_mammo_boilerplate(text, FORMAL, marks)[:2] == ASKED
    kept, removed = ris.staged_edit_lines(text)
    assert line in kept + removed  # and the physician sees it, whichever way it goes


def test_q03_category_that_the_report_says_too_is_no_loss():
    formal = FORMAL.replace(density_line("B", "b"), density_line("B", "c"))
    assert ris.replace_mammo_boilerplate(f"{OLD_C}\n{MARKERS}", formal)[:2] == (formal, "replaced_boilerplate")
    assert ris.replace_mammo_boilerplate(f"{OLD_C}\n{MARKERS}", formal, (store.UNKNOWN_TEXT,))[:2] == ASKED


@pytest.mark.parametrize("edited", [
    TEMPLATE.replace("bilateral breasts", "left breast"),                       # the opening sentence
    TEMPLATE.replace("bilateral breasts", "left breast").replace("20// :\n", ""),
    TEMPLATE.replace("Comparison with previous study: Yes:\n20// :\n", "").replace("bilateral breasts", "left breast"),
    TEMPLATE.replace("smoothly", "with difficulty"),
    TEMPLATE.replace("20// :", "20// :\n2024/05/01 : BI-RADS category 2, synthetic remark"),
    TEMPLATE.replace("20// :", "2024/05/01"),
    "> technique: Full-Field Digital Mammography, synthetic remark\n" + MARKERS,
    "> S/p left mastectomy.\n> Comparison: 2024/05/01 synthetic remark\n" + MARKERS,
    MARKERS.split("\n")[1] + "\n" + MARKERS,                                    # one of the benign lines twice
    OLD_C + "\n" + MARKERS.split("\n")[0],                                      # only one benign line left
])
def test_q03_other_lines_above_follow_the_same_rule(edited):
    for marks in UNMARKED:
        assert ris.replace_mammo_boilerplate(edited, FORMAL, marks)[:2] == ASKED


def test_q03_chosen_replacement_from_line_one_removes_nothing_unproven():
    typed = OLD("c", "dense with a new left focal asymmetry.")
    assert typed in ris.replace_from_line1(f"{typed}\n{MARKERS}", FORMAL)


def test_q03_nothing_is_written_before_the_answer(monkeypatch, endpoint):
    calls = ris_with(monkeypatch, OLD("c", "dense with a new left focal asymmetry.") + "\n" + MARKERS)
    result = ris.inject_mammo_report(FORMAL, TARGET.pid)
    assert result.error == "STAGED_TEXT_EDITED" and "insert_text" not in [cmd for cmd, _text in calls]


# ------------------------------------------------------------------ Q04: whose content the form holds


def reading(acc, *, proven=True, pid=TARGET.pid, exam=TARGET.exam):
    """RIS shows `acc` on screen; without proof there is no usable worklist row."""
    if proven:
        return {**other_demo(acc), "patientId": pid, "examDate": exam,
                "verifiedOrder": dict(pid=pid, acc=acc, exam=exam, image="")}
    return {**ris._empty_demographics(ok=True, bridge_running=True, agent_version=17, message="synthetic"),
            "patientId": pid, "accessionNo": acc, "orderAccession": acc}


A, A001 = TARGET.acc, PACS


def synced(win, demo):
    """RIS synchronised and the lookup answered; finishing would stop at a pending lookup otherwise."""
    win.apply_ris_demographics(demo)
    win._assoc_checks[7].setChecked(True)
    win._prior_loading, win._order_name = False, ""
    told = []
    win._set_status = lambda text, tone="": told.append(text)
    return told


def filled(win):
    return win._assoc_checks[7].isChecked()


@pytest.mark.parametrize("steps, kept", [
    ([(A, True), (A001, False), (A001, True)], False),
    ([(A, True), (A, False), (A, True)], True),
    ([(A, True), (A, False), (A001, True)], False),
    ([(A, True), (A001, False), (A, True)], True),
    ([(A, True), (A001, False), (A001, False), (A, False), (A001, True)], False),
    ([(A, False), (A, True)], True),
    ([(A, False), (A001, True)], False),
    ([(A, False), (A001, False), (A001, True)], False),
    ([(A001, False), (A, True)], False),
    ([(A001, True), (A, False), (A, True)], False),
])
def test_q04_content_never_moves_to_another_order(physician, steps, kept):
    win = physician.win
    win.apply_ris_demographics(reading(*steps[0][:1], proven=steps[0][1]))
    win._assoc_checks[7].setChecked(True)
    for acc, proven in steps[1:]:
        win.apply_ris_demographics(reading(acc, proven=proven))
    assert filled(win) is kept
    assert win._form_order["acc"] == steps[-1][0] and win._form_order["proven"]


def test_q04_finish_stays_with_the_order_of_the_form(env, physician):
    """No further sync at all: RIS moves on while the report is open, with and without proof."""
    win = physician.win
    for now in (reading(A001, proven=False), reading(A001)):
        win.clear_form()
        told = synced(win, reading(A))
        physician.answer = QMessageBox.StandardButton.Yes
        physician.demo = now
        win.finish_and_submit()
        assert "與表單不同，未注入" in told[-1]  # and not for some other reason
        assert physician.writes == [] and list(env.glob("ms-read-*")) == []


def test_q04_reading_without_proof_is_asked_about_when_it_is_the_same_order(env, physician):
    win = physician.win
    synced(win, reading(A))
    physician.demo = reading(A, proven=False)
    win.finish_and_submit()
    assert len(physician.asked) == 1 and handoff_progress.UNIDENTIFIED in physician.asked[0] and physician.writes == []


def test_q04_held_reading_says_so_and_keeps_the_form(physician, monkeypatch):
    win = physician.win
    win.apply_ris_demographics(reading(A))
    win._assoc_checks[7].setChecked(True)
    before = win.collect_patient_info()
    physician.demo = {**reading(A001, proven=False), "patientName": "synthetic"}
    told = []
    monkeypatch.setattr(win, "_set_status", lambda text, _tone="": told.append(text))
    win.sync_from_ris()
    assert win.collect_patient_info() == before and "無法確認" in told[-1]  # no "synchronised" on top
    from workstation.schema import encode_payload
    payload = encode_payload([dict(type="arch", side="Lt")], pid_candidates=[TARGET.pid])
    assert win.apply_workstation_payload(payload) is False  # whose findings are these?
    assert win.all_finding_cards() == [] and win._pending_payload
    physician.demo = reading(A)
    win._resync_and_apply_pending()
    assert len(win.all_finding_cards()) == 1 and win._pending_payload is None


def test_q04_same_order_without_proof_keeps_draft_and_identity(env, physician):
    publish(env, FOUND)
    physician.show()
    loads = []
    physician.win._prior_loader.load = lambda *args: loads.append(args)
    comparison = physician.win._comparison
    physician.win.apply_ris_demographics(reading(A, proven=False))
    assert "2024/05/01" in comparison and physician.win._comparison == comparison
    assert loads == [(TARGET.pid, A, TARGET.exam, PACS, True)]


def test_q04_left_study_date_is_no_other_order(physician):
    physician.show()
    physician.win._exam_date_field.setText("2026-12-17")
    physician.win.apply_ris_demographics(dict(DEMO))
    assert filled(physician.win)


def test_q04_row_of_an_order_with_a_similar_accession_gives_no_accession(env, monkeypatch, endpoint):
    """Screen A001, row still on A: the day and the draft of A may not be looked up under A001."""
    demo = demographics(monkeypatch, visibleAccessionNo=PACS, accessionNo=TARGET.acc, rawAccessNo=TARGET.acc,
                        imageAccessNo="")
    assert demo["verifiedOrder"] is None and ris.order_accession(demo) == ""
    from app.main import RightPcController as C
    assert not C._on_screen(demo, ("12345", PACS))
    assert not C._on_screen(demographics(monkeypatch, **OTHER_ROW), ("12345", TARGET.acc))
    assert C._on_screen(demographics(monkeypatch), ("12345", TARGET.acc))


# ------------------------------------------------------------------ Q05: one case for claim, fingerprint and sent


def test_q05_draft_of_another_order_is_never_claimed_for_this_one(env, physician):
    """loader = B, shown = A, RIS = B."""
    b = ris_follow.Target(TARGET.pid, "Mg-0009", TARGET.exam)
    publish(env, FOUND)
    physician.show()
    shown = physician.win._current_prior_case
    assert shown == (TARGET.case.key, TARGET.exam, 1)
    before = names(env)
    physician.answer = QMessageBox.StandardButton.Yes  # there is nothing to agree to
    loader = SimpleNamespace(expected=b.case.key, exam=b.exam)
    assert physician.win._claim_ris(loader, shown, other_demo(b.acc)) is False
    assert handoff_progress.MOVED in physician.asked[0]
    assert physician.win._claimed_case is None and physician.win._claimed_order is None and names(env) == before


def test_q05_claim_fingerprint_and_sent_are_one_case(env, physician, monkeypatch):
    """B is loaded but has no draft: revision 0 of B, never the revision of whatever was shown before."""
    b = ris_follow.Target(TARGET.pid, "Mg-0009", TARGET.exam)
    publish(env, FOUND)
    physician.demo = other_demo(b.acc)
    win = physician.win
    win.apply_ris_demographics(dict(physician.demo))
    win._prior_loader.expected, win._prior_loader.exam = b.case.key, b.exam
    win._apply_prior(prior.lookup(b.pid, b.acc, b.exam, screen=True))
    win._assoc_checks[7].setChecked(True)
    asked = []
    monkeypatch.setattr(handoff_progress, "staged_texts", lambda claimed: asked.append(claimed) or ())
    win._order_name = physician.demo["orderName"]
    win.finish_and_submit()
    assert win._claimed_case == (b.case.key, b.exam, 0) and asked == [win._claimed_case]
    assert [kw["verified_order"]["acc"] for kw in physician.writes] == [b.acc]
    assert store.latest(env, "read", b.case).state == "sent" and store.latest(env, "read", TARGET.case) is None


def test_q05_result_found_under_the_proven_pacs_form_is_this_order(env, physician):
    publish(env, FOUND)
    physician.show()
    loader = SimpleNamespace(expected=PACS_CASE.key, exam=TARGET.exam)
    assert physician.win._claim_ris(loader, physician.win._current_prior_case, dict(DEMO)) and physician.asked == []


def test_q05_progress_never_takes_the_date_of_the_left_pc(env, physician):
    publish(env, FOUND)
    win = physician.win
    win._exam_date_field.setText("2026-12-17")
    win._prior_loader.expected, win._prior_loader.exam = TARGET.case.key, ""
    win._apply_prior(prior.lookup(*ASK, screen=True))
    assert win._current_prior_case is None and list(env.glob("ms-read-*")) == []


# ------------------------------------------------------------------ Q06, Q07: what was seen, and when


def outcome_of(env, pub):
    """(what the physician is offered, whether the assistant's temp-save goes through) without writing."""
    found = prior.lookup(*ASK, screen=True)
    try:
        proof = pipeline._shared_side(env, pub, TARGET)
    except TypeError:
        proof = pipeline._shared_side(env, pub)
    return found.imaged_side, proof.side


def stored_in_every_order(tmp_path, monkeypatch, seen):
    """The result for each order of writing, each in a folder of its own."""
    results = set()
    for n, order in enumerate(itertools.permutations(seen)):
        folder = tmp_path / f"order{n}"
        folder.mkdir()
        monkeypatch.setattr(sync, "configured_folder", lambda folder=folder: folder)
        pub = publish(folder)
        for side, when in order:
            store.record_side(folder, pub.case, side, prior=1, draft=1, batch=when)
        port = Port()
        state = pipeline.verify_and_stage(folder, pub, TARGET, port, auto=True, imaged="B").state
        results.add((*outcome_of(folder, pub), state, len(port.orders)))
    return results


@pytest.mark.parametrize("seen, side", [
    ([("L", ""), ("R", T(9)), ("B", T(10))], ""),       # the unknown one may be the newest
    ([("B", ""), ("R", T(9)), ("B", T(10))], "B"),      # it agrees, and R is certainly older than B
    ([("B", ""), ("B", T(9)), ("B", T(10))], "B"),
    ([("R", T(8)), ("", T(9)), ("B", T(10))], "B"),
    ([("B", T(8)), ("R", T(9)), ("", T(10))], ""),
    ([("R", T(9)), ("B", T(9)), ("B", T(10))], "B"),    # both sides of the contradiction are older
    ([("R", T(10)), ("B", T(10)), ("B", T(9))], ""),
    ([("L", T(8)), ("R", T(9)), ("B", T(10)), ("B", "")], "B"),
])
def test_q06_result_never_depends_on_the_order_of_writing(tmp_path, env, monkeypatch, seen, side):
    results = stored_in_every_order(tmp_path, monkeypatch, seen)
    expected = (side, side, "saved" if side == "B" else "manual", int(side == "B"))
    assert results == {expected}


@pytest.mark.parametrize("first, second, side", [
    ((T(9), T(10)), (T(11), T(12)), "B"),   # certainly later
    ((T(9), T(11)), (T(10), T(12)), ""),    # overlapping and contradictory
    ((T(9), T(12)), (T(10), T(11)), ""),
    ((T(9), T(10)), (T(10), T(11)), ""),    # touching proves nothing
])
def test_q07_only_a_certainly_later_query_wins(tmp_path, env, monkeypatch, first, second, side):
    seen = [("R", "/".join(first)), ("B", "/".join(second)), ("B", "/".join(second))]
    assert {r[:2] for r in stored_in_every_order(tmp_path, monkeypatch, seen)} == {(side, side)}


class FakeTime:
    """One monotonic clock per PC and the shared clock they both can read."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        self.offset = 0.0
        monkeypatch.setattr(store.time, "monotonic", lambda: self.now + self.offset)
        monkeypatch.setattr(store, "shared_now", lambda _folder: 1_800_000_000 + self.now)


def run_batch(clock, folder, env, *, offset, start, seen_at, end, images):
    """One PC's batch: X is read around `seen_at`, the batch ends at `end`."""
    ref = batch.Outcome.ref(batch.Row(TARGET.pid, TARGET.acc, "20261219"))
    row_ = batch.Row(TARGET.pid, TARGET.acc, "20261219", "77")
    script = [(seen_at - 5, "CASE 0 start"), (seen_at, f"STUDY 0 {ref[0]} {ref[1]} 77"),
              (seen_at, f"SIDES 0 {ref[0]} {ref[1]} 77 {images[0]} {images[1]} 0 0"), (seen_at + 5, "CASE 0 done 0"),
              (seen_at + 6, "CASE 1 start"), (end, "CASE 1 done 0"), (end, "DONE")]

    def lines():
        for at, line in script:
            clock.now, clock.offset = at, offset
            yield line + "\n"

    proc = SimpleNamespace(stdin=io.StringIO(), stdout=lines(), wait=lambda: 0)
    people = [(TARGET.pid, "20261219"), ("0099999", "20261219")]
    clock.now, clock.offset = start, offset
    first = store.read_clock(env)
    run_ = batch.execute(proc, people)
    assert not run_.stop
    clock.now, clock.offset = end, offset
    return lambda: review.save_batch([row_], people, run_.outcomes, folder=folder, shared=env, clock=first)


def test_q07_time_of_the_case_counts_not_the_end_of_the_batch(env, tmp_path, monkeypatch):
    """PC A reads X first and finishes last; PC B reads X later and finishes first."""
    clock = FakeTime(monkeypatch)
    minute = 60.0
    b_folder, a_folder = tmp_path / "b", tmp_path / "a"
    save_a = run_batch(clock, a_folder, env, offset=5000, start=0, seen_at=1 * minute, end=10 * minute, images=(2, 0))
    # B runs in between, on a PC with another monotonic clock.
    save_b = run_batch(clock, b_folder, env, offset=-90, start=2 * minute, seen_at=3 * minute, end=4 * minute, images=(2, 2))
    save_b()
    clock.now, clock.offset = 10 * minute, 5000
    save_a()
    a, b = review.load_all(a_folder)[0], review.load_all(b_folder)[0]
    assert all(store.BATCH.fullmatch(r.stamp) and "/" in r.stamp for r in (a, b))
    for order in ((a, b), (b, a)):
        seen = [(review.observed_side(r), r.stamp) for r in order]
        assert store.Evidence(store.settle_seen(seen)).side == "B"
    pub = published_with(env, sync.Result("first"), "B", b.stamp)
    published_with(env, FOUND, "R", a.stamp, pub)  # A publishes last, too
    assert prior.lookup(*ASK, screen=True).imaged_side == "B"


@pytest.mark.parametrize("lost", ["before", "after", "both", "jump"])
def test_q07_without_a_clock_nothing_is_called_newer(env, tmp_path, monkeypatch, lost):
    clock = FakeTime(monkeypatch)
    first = None if lost in ("before", "both") else store.Clock(0, 1_800_000_000, 0)
    clock.now = 600
    if lost in ("after", "both"):
        monkeypatch.setattr(store, "shared_now", lambda _f: (_ for _ in ()).throw(OSError()))
    elif lost == "jump":
        monkeypatch.setattr(store, "shared_now", lambda _f: 1_800_009_000)
    out = SimpleNamespace(state="none", priors=[], reason="", began=10.0, ended=20.0, study_key=lambda _row: "",
                          sides=lambda _row: (None, ""))
    rows = [SimpleNamespace(pid=TARGET.pid, acc=TARGET.acc, exam=TARGET.exam)]
    review.save_batch(rows, [(TARGET.pid, "")], [out], folder=tmp_path / "r", shared=env, clock=first)
    stamp = review.load_all(tmp_path / "r")[0].stamp
    assert stamp == "" or stamp.startswith("/")  # no start: it can never win against anything


# ------------------------------------------------------------------ Q06: nothing, unclear and contradictory


@pytest.mark.parametrize("images, removed, side", [
    ((2, 0, 0, 1), ("R",), ""), ((0, 0, 0, 2), ("R",), ""),   # an image nobody can assign
    ((2, 0), ("R",), ""), ((0, 2), ("R",), "L"), (None, ("R",), "L"),
])
def test_q06_unclear_images_are_not_missing_images(env, tmp_path, images, removed, side):
    record = local_record()
    counts = replace(record.images, right=images[0], left=images[1], both=(images + (0, 0))[2],
                     unknown=(images + (0, 0))[3]) if images else None
    session, _folder = session_with(env, tmp_path, replace(record, images=counts))
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.set_sides(mastectomy=removed)
    session.complete(WHO)
    assert prior.lookup(*ASK, screen=True).imaged_side == side


def test_q06_contradiction_is_not_settled_by_the_history(env):
    pub = published_with(env, sync.Result("first", mastectomy=("R",)), "L", T(9))
    assert prior.lookup(*ASK, screen=True).imaged_side == "L"
    store.record_side(env, pub.case, "B", prior=1, draft=1, batch=T(9))
    found = prior.lookup(*ASK, screen=True)
    assert found.imaged_side == "" and prior.SIDE_CONFLICT in found.message


@pytest.mark.parametrize("damage", ["file", "older build"])
def test_q06_record_nobody_can_read_counts_as_unclear(env, damage):
    pub = published_with(env, sync.Result("first", mastectomy=("R",)), "R", T(9))
    path, = env.glob("ms-side-*")
    path.write_bytes(b"{}" if damage == "file" else path.read_bytes().replace(b'"schema":4', b'"schema":3'))
    assert prior.lookup(*ASK, screen=True).imaged_side == ""
    store.record_side(env, pub.case, "L", prior=1, draft=1, batch=T(10))  # seen before that file was stored
    assert prior.lookup(*ASK, screen=True).imaged_side == ""
    store.record_side(env, pub.case, "L", prior=1, draft=1, batch="2999-01-01T00:00:00")
    assert prior.lookup(*ASK, screen=True).imaged_side == "L"


def test_q06_version_whose_evidence_was_not_stored_proves_no_side(env, monkeypatch):
    v1 = published_with(env, sync.Result("first"), "R", T(9))
    with monkeypatch.context() as m:
        m.setattr(store, "_record_seen", lambda *_a, **_k: (_ for _ in ()).throw(OSError("synthetic")))
        v2 = published_with(env, sync.Result("first", mastectomy=("R",)), "L", T(10), v1)
    assert prior.lookup(*ASK, screen=True).imaged_side == ""  # not "left" because of the history alone
    assert pipeline.verify_and_stage(env, v2, TARGET, Port(), auto=True, imaged="L").state == "manual"
    published_with(env, sync.Result("first"), None, "", v2)  # nobody may forget that something is missing
    assert prior.lookup(*ASK, screen=True).imaged_side == ""


def test_q06_evidence_under_the_pacs_accession_takes_part(env):
    corrected(env, FOUND, PACS_CASE)
    store.record_side(env, PACS_CASE, "R", prior=1, batch=T(10))
    pub = published_with(env, sync.Result("first"), "B", T(9))
    assert prior.lookup(*ASK, PACS, screen=True).imaged_side == ""
    port = Port()
    assert pipeline.verify_and_stage(env, pub, WITH_PACS, port, auto=True, imaged="B").state != "saved"
    assert port.orders == []


# ------------------------------------------------------------------ Q08: a comparison is owed next to a decision


def owed_next_to_newer(env, tmp_path, monkeypatch):
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_state("none")
    corrected(env, NEWER)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    old = session.work.newer
    assert old is not None and session.work.due is None
    with monkeypatch.context() as m:
        m.setattr(session, "shared", lambda: None)
        session.on_reading(read(TARGET))
        assert session.work.due and session.work.newer is old
        with pytest.raises(ValueError):
            session.complete(WHO)
    return session, old


@pytest.mark.parametrize("how", ["complete", "recheck"])
def test_q08_owed_comparison_comes_first_and_edits_stay(env, tmp_path, monkeypatch, how):
    session, old = owed_next_to_newer(env, tmp_path, monkeypatch)
    before = names(env)
    with pytest.raises(ValueError):
        session.keep_edits(old)  # an answer to the question before
    assert not session.blocked()
    if how == "complete":
        with pytest.raises(sync.Conflict):
            session.complete(WHO)
    else:
        session.recheck()
    assert names(env) == before and session.work.due is None
    fresh = session.work.newer
    assert fresh is not old and fresh.target.image == "" and session.work.result().state == "none"
    with pytest.raises(ValueError):
        session.keep_edits(old)
    assert session.blocked() == session_mod.CHOOSE
    session.keep_edits(fresh)
    assert session.complete(WHO).result.state == "none" and store.listing(env).links == set()


def test_q08_recheck_that_fails_again_still_owes(env, tmp_path, monkeypatch):
    session, _old = owed_next_to_newer(env, tmp_path, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(sync, "read", lambda *_a: (_ for _ in ()).throw(OSError()))
        session.recheck()
        assert session.work.due and session_mod.OWED in session.message
    session.save_local()
    session.open(session.work.latest)  # a detour over this PC's own store loses nothing either
    assert session.work.newer is not None and session.work.result().state == "none"


def test_q08_window_offers_the_recheck(env, window, monkeypatch):
    win = window(Port(), auto=False)
    win._set_state("first")
    corrected(env, NEWER)
    win._complete()
    old = win.session.work.newer
    assert old is not None
    with monkeypatch.context() as m:
        m.setattr(win.session, "shared", lambda: None)
        win.session.on_reading(read(ris_follow.Target(TARGET.pid, TARGET.acc, TARGET.exam, PACS)
                                    if not win.session.work.target.image else TARGET))
        win.refresh_view()
    assert win.session.work.due and win.btn_keep.isVisibleTo(win) and win.btn_keep.text() == "重新核對"
    asked = []
    win._confirm = lambda _title, text: asked.append(text) or True
    win._keep_edits()
    assert asked == [] and win.session.work.due is None  # the comparison only, no decision yet
    assert win.session.work.newer is not old and win.btn_keep.text() == "保留我的修改"
    win._keep_edits()
    assert len(asked) == 1 and win.session.work.newer is None


# ------------------------------------------------------------------ Q09: sent, but nobody knows what it did


UNCONFIRMED = ["WRITTEN_UNCONFIRMED", "WRITE_OUTCOME_UNKNOWN", "EDT_OUTCOME_UNKNOWN", "EDT_ERROR: synthetic"]


@pytest.mark.parametrize("upload", [True, False])
@pytest.mark.parametrize("code", UNCONFIRMED)
def test_q09_unconfirmed_write_is_neither_sent_nor_not_written(env, physician, monkeypatch, code, upload):
    publish(env, FOUND)
    physician.show()
    win, told = physician.win, []
    if upload:
        monkeypatch.setattr(win, "_check_order", lambda _demo: True)
        monkeypatch.setattr("app.ui_main_window.generate_odt_bytes", lambda *_a, **_k: b"x")
        win._upload_report = lambda *_a, **_k: {"ok": True}
    else:
        win._order_name = physician.demo["orderName"]
    win._inject_ris = lambda *_a, **kw: physician.writes.append(kw) or ris._fail(code)
    monkeypatch.setattr(win, "_set_status", lambda text, tone="": told.append((text, tone)))
    assert win.finish_and_submit() is False
    text, tone = told[-1]
    assert "已執行寫入，結果待核對" in text and "未注入" not in text and tone == "danger"
    assert len(physician.writes) == 1  # never tried again by itself
    assert store.latest(env, "read", TARGET.case).state == "reading"


@pytest.mark.parametrize("inject, state", [(True, "reading"), (False, "sent")])
def test_q09_upload_alone_is_sent_only_when_ris_was_not_asked_for(env, physician, monkeypatch, inject, state):
    publish(env, FOUND)
    physician.show()
    win = physician.win
    monkeypatch.setattr(win, "_check_order", lambda _demo: True)
    monkeypatch.setattr("app.ui_main_window.generate_odt_bytes", lambda *_a, **_k: b"x")
    win._upload_report = lambda *_a, **_k: {"ok": True}
    win._auto_ris_chk.setChecked(inject)
    win._inject_ris = lambda *_a, **_kw: ris._fail("PATIENT_MISMATCH")
    win.finish_and_submit()
    assert store.latest(env, "read", TARGET.case).state == state


@pytest.mark.parametrize("answer, code", [
    (TimeoutError("synthetic"), "WRITE_OUTCOME_UNKNOWN"), (ConnectionResetError(), "WRITE_OUTCOME_UNKNOWN"),
    (json.JSONDecodeError("x", "", 0), "WRITE_OUTCOME_UNKNOWN"), ({}, "WRITE_OUTCOME_UNKNOWN"),
    ({"ok": False}, "WRITE_OUTCOME_UNKNOWN"), ({"ok": False, "error": "EDT_ERROR: x"}, "EDT_ERROR: x"),
    (ConnectionRefusedError(), "BRIDGE_NOT_RUNNING"), ({"ok": False, "error": "EDT_TIMEOUT"}, "EDT_TIMEOUT"),
])
def test_q09_lost_answer_after_the_command_is_not_a_failure_to_write(monkeypatch, endpoint, answer, code):
    ris_with(monkeypatch, "")
    real = ris._request

    def request(cmd, *args, **kw):
        if cmd != "insert_text":
            return real(cmd, *args, **kw)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(ris, "_request", request)
    result = ris.inject_mammo_report(FORMAL, TARGET.pid)
    assert not result.ok and result.error == code
    assert result.unconfirmed is (code not in ("BRIDGE_NOT_RUNNING", "EDT_TIMEOUT"))


# ------------------------------------------------------------------ one accession, one exam day


def day_result(env, target=OTHER_DAY, kind="prior"):
    if kind == "prior":
        return corrected(env, FOUND, target.case)
    if kind == "draft":
        return publish(env, target=target)
    if kind == "read":
        return store.add_progress(env, target.case, 0, "reading", base=0)
    return store.publish_list(env, "2026-12-19", [target.case])


def unguarded_list(env, day="2026-12-18", case=OTHER_DAY.case):
    """What a program without exam_day still does: it lists an order without looking at its day."""
    work = store.merge_list(None, day, [case])
    path = store._list_path(env, day.replace("-", ""), 1)
    if not path.exists():
        path.write_bytes(store._encode_list(work))


@pytest.mark.parametrize("kind", ["prior", "draft", "read", "list"])
def test_day_other_exam_day_stops_every_path(env, tmp_path, physician, kind):
    day_result(env, kind=kind)
    before = names(env)
    session, folder = session_with(env, tmp_path, local_record())
    session.on_reading(read(TARGET))
    assert session.work is None and exam_day.DAY_CLASH in session.message and session.blocked()
    with pytest.raises(exam_day.ExamChanged):
        publish(env)
    with pytest.raises(exam_day.ExamChanged):
        review.publish(local_record(), env, folder=folder, assistant=WHO)
    found = prior.lookup(*ASK, screen=True)
    assert found.exam_conflict and found.block == "" and found.message.startswith(exam_day.DAY_CLASH)
    handoff = handoff_progress.claim(TARGET.case.key, TARGET.exam, screen=True)
    assert handoff.startswith(exam_day.DAY_CLASH)
    assert status.case_state(env, TARGET.case).note.startswith(exam_day.DAY_CLASH)
    rows = [SimpleNamespace(pid=TARGET.pid, acc=TARGET.acc, exam=TARGET.exam)]
    if kind != "list":
        assert store.EXAMS_DIFFER in store.publish_day_list(env, rows, "2026-12-19")
        assert not any(name.startswith("ms-list") and json.loads((env / name).read_text())["entries"]
                       for name in names(env))
    else:
        assert store.EXAMS_DIFFER in store.publish_day_list(env, rows, "2026-12-19") and names(env) == before


def test_day_physician_report_is_blocked_not_asked_about(env, physician):
    win = physician.win
    synced(win, dict(DEMO))
    win._order_name = DEMO["orderName"]
    corrected(env, FOUND, OTHER_DAY.case)
    physician.answer = QMessageBox.StandardButton.Yes
    win.finish_and_submit()
    assert len(physician.asked) == 1 and exam_day.DAY_CLASH in physician.asked[0]
    assert physician.writes == [] and list(env.glob("ms-read-*")) == []
    # The form itself knows the day, too.
    told = []
    win._set_status = lambda text, _tone="": told.append(text)
    assert win.apply_ris_demographics(reading(A, exam=OTHER_DAY.exam)) is False
    assert exam_day.DAY_CLASH in told[-1] and filled(win) and win._form_order["exam"] == TARGET.exam


def test_day_assistant_edits_are_kept_and_not_carried_over(env, tmp_path):
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.on_reading(read(OTHER_DAY))
    assert exam_day.DAY_CLASH in session.message and session.blocked() and session.work.target.exam == TARGET.exam
    session.save_local()
    assert session.work is None and exam_day.DAY_CLASH in session.message
    session, _folder = session_with(env, tmp_path)  # restarted: the edits on this PC still know the day
    session.on_reading(read(OTHER_DAY))
    assert session.work is None and exam_day.DAY_CLASH in session.message
    session.on_reading(read(TARGET))
    assert session.work.result().state == "first"


def test_day_local_record_with_another_day_is_no_match_and_not_replaced(env, tmp_path):
    session, folder = session_with(env, tmp_path, local_record())
    session.on_reading(read(OTHER_DAY))
    assert session.work is None and exam_day.DAY_CLASH in session.message
    out = SimpleNamespace(state="none", priors=[], reason="", study_key=lambda _row: "", sides=lambda _row: (None, ""))
    rows = [SimpleNamespace(pid=TARGET.pid, acc=TARGET.acc, exam=OTHER_DAY.exam)]
    counts = review.save_batch(rows, [(TARGET.pid, "")], [out], folder=folder)
    assert counts["clashes"] == 1 and review.load_all(folder)[0].exam == TARGET.exam


def test_day_clash_right_before_the_automatic_write(env):
    pub = publish(env)
    port = Port(before=lambda: unguarded_list(env))
    out = run(env, pub, port)
    assert port.orders == [] and out.state != "saved" and exam_day.DAY_CLASH in out.message


def test_day_list_leaves_only_the_doubtful_order_out(env):
    day_result(env)
    rows = [SimpleNamespace(pid=TARGET.pid, acc=acc, exam=TARGET.exam) for acc in (TARGET.acc, "Mg-0009")]
    warning = store.publish_day_list(env, rows, "2026-12-19")
    assert warning.startswith("1 " + store.EXAMS_DIFFER) and TARGET.acc in warning and "Mg-0009" not in warning
    assert [e.key for e in store.read_list(env, "2026-12-19").entries] == [
        sync.Case.identify(TARGET.pid, "Mg-0009", TARGET.exam).key]
