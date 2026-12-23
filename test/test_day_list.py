"""The day's list index is published right after the PACS batch query, and a failure is shown."""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest
from bridge import handoff_store as store
from bridge import prior_batch as batch
from bridge import prior_review as review
from bridge import prior_review_window as ui
from bridge import prior_sync as sync

DAY = "2026-12-19"


def day_rows() -> list[batch.Row]:
    return [batch.Row("0012345", "MG-A1", "20261219"), batch.Row("0012346", "MG-A2", "20261219")]


# ---------------------------------------------------------------- the index


def test_publish_and_publish_again(tmp_path) -> None:
    assert store.publish_day_list(None, day_rows(), DAY) == ""  # no shared folder configured
    assert store.publish_day_list(tmp_path, day_rows(), DAY) == ""
    assert store.publish_day_list(tmp_path, day_rows(), DAY) == ""
    (path,) = tmp_path.iterdir()
    assert len(store.read_list(tmp_path, DAY).entries) == 2
    assert not any(text in path.name + path.read_text() for text in ("0012345", "0012346", "MG-A1"))


def test_later_list_is_added_and_the_first_file_kept(tmp_path) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    first = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert store.publish_day_list(tmp_path, day_rows(), DAY) == ""
    work = store.read_list(tmp_path, DAY)
    assert [(e.seq, e.batch) for e in work.entries] == [(1, 1), (2, 2)] and work.revision == 2
    assert all((tmp_path / name).read_bytes() == data for name, data in first.items())


def test_two_computers_at_once_lose_nothing(tmp_path) -> None:
    go = threading.Barrier(2)
    said = []

    def publish(row) -> None:
        go.wait()
        said.append(store.publish_day_list(tmp_path, [row], DAY))

    threads = [threading.Thread(target=publish, args=(row,)) for row in day_rows()]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert said == ["", ""] and len(store.read_list(tmp_path, DAY).entries) == 2


def test_failure_gives_a_warning_and_a_log_entry(tmp_path, caplog) -> None:
    blocked = tmp_path / "not-a-folder"
    blocked.write_text("x")
    with caplog.at_level(logging.WARNING, logger=store.__name__):
        warning = store.publish_day_list(blocked, day_rows(), DAY)
    assert warning.startswith(store.LIST_PUBLISH_FAILED) and "原因：" in warning
    assert any("ms-list" in record.getMessage() for record in caplog.records)


def corrected_rows() -> list[batch.Row]:
    return [batch.Row("0012345", "MG-A1", "20261218"), batch.Row("0012347", "MG-A3", "20261219")]


def test_corrected_exam_day_is_reported_and_only_changed_when_confirmed(tmp_path) -> None:
    store.publish_day_list(tmp_path, day_rows(), DAY)
    first = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    warning = store.publish_day_list(tmp_path, corrected_rows(), DAY)
    assert warning == "1 " + store.LIST_EXAMS_DIFFER
    conflicts: list[store.ExamConflict] = []
    assert store.publish_day_list(tmp_path, corrected_rows(), DAY, conflicts=conflicts) == ""
    assert conflicts == [store.ExamConflict("0012345", "MG-A1", "2026-12-19", "2026-12-18")]
    work = store.read_list(tmp_path, DAY)
    assert [e.exam for e in work.entries] == ["2026-12-19"] * 3 and work.revision == 2

    assert store.publish_day_list(tmp_path, corrected_rows(), DAY, confirmed=conflicts) == ""
    after = store.read_list(tmp_path, DAY)
    assert [(e.exam, e.seq, e.batch) for e in after.entries] == [
        ("2026-12-18", 1, 1), ("2026-12-19", 2, 1), ("2026-12-19", 3, 2)]
    assert [e.key for e in after.entries] == [e.key for e in work.entries]
    assert (after.revision, after.batches) == (3, 2)
    assert all((tmp_path / name).read_bytes() == data for name, data in first.items())


def conflicts_of(folder, rows) -> list[store.ExamConflict]:
    found: list[store.ExamConflict] = []
    assert store.publish_day_list(folder, rows, DAY, conflicts=found) == ""
    return found


def exams(folder, day: str = DAY) -> list[str]:
    return [e.exam for e in store.read_list(folder, day).entries]


def finish(folder, row: batch.Row) -> sync.Case:
    """The assistant has published this order's prior studies."""
    case = sync.Case.identify(row.pid, row.acc, row.exam)
    sync.publish(folder, sync.Snapshot(case), sync.Result("first"), assistant=sync.ASSISTANTS[0])
    return case


def later(rows: list[batch.Row], exam: str) -> list[batch.Row]:
    return [batch.Row(r.pid, r.acc, exam) for r in rows]


def test_exam_day_is_not_changed_once_there_is_a_completion_record_for_it(tmp_path) -> None:
    """M07: the index alone would leave a record that nobody can read any more."""
    store.publish_day_list(tmp_path, day_rows(), DAY)
    case = finish(tmp_path, day_rows()[0])
    found = conflicts_of(tmp_path, later(day_rows(), "20261218"))
    assert [c.locked for c in found] == [True, False]
    # Also when it was published only after the assistant was asked
    confirmed = [replace(c, locked=False) for c in found]
    warning = store.publish_day_list(tmp_path, later(day_rows(), "20261218"), DAY, confirmed=confirmed)
    assert exams(tmp_path) == ["2026-12-19", "2026-12-18"]
    assert warning.startswith("1 " + store.LIST_EXAMS_LOCKED) and "MG-A1" in warning and "MG-A2" not in warning
    snapshot = sync.read(tmp_path, case)
    assert snapshot.completion and snapshot.result.state == "first"
    listed = store.read_list(tmp_path, DAY).entries
    assert sync.scan(tmp_path, [sync.Case(e.key, e.exam) for e in listed])[1] == set()


@pytest.mark.parametrize("kind", ["draft", "ris", "read"])
def test_drafts_receipts_and_progress_hold_the_exam_day_too(tmp_path, kind) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    row = day_rows()[0]
    case = sync.Case.identify(row.pid, row.acc, row.exam)
    if kind == "draft":
        store.publish_draft(tmp_path, case, prior_base=sync.Snapshot(case), draft_base=0, result=sync.Result("first"),
                            reference=store.Reference(), assistant=sync.ASSISTANTS[0])
    elif kind == "ris":
        store.add_receipt(tmp_path, case, 1, "staging", store.new_op(), base=0)
    else:
        store.add_progress(tmp_path, case, 0, "reading", base=0)
    (conflict,) = conflicts_of(tmp_path, later([row], "20261218"))
    assert conflict.locked
    store.publish_day_list(tmp_path, later([row], "20261218"), DAY, confirmed=[conflict], conflicts=[])
    assert exams(tmp_path) == ["2026-12-19"]


def test_index_may_follow_records_that_already_have_the_corrected_day(tmp_path) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    corrected = later(day_rows()[:1], "20261218")
    finish(tmp_path, corrected[0])
    (conflict,) = conflicts_of(tmp_path, corrected)
    assert not conflict.locked
    assert store.publish_day_list(tmp_path, corrected, DAY, confirmed=[conflict]) == ""
    assert exams(tmp_path) == ["2026-12-18"]


def test_only_the_confirmed_exam_days_change_and_only_from_what_was_shown(tmp_path) -> None:
    """M08: while the assistant is asked about A, another computer corrects B, or A itself."""
    store.publish_day_list(tmp_path, day_rows(), DAY)
    mine = [batch.Row("0012345", "MG-A1", "20261218"), day_rows()[1]]
    (about_a,) = conflicts_of(tmp_path, mine)
    peer = [day_rows()[0], batch.Row("0012346", "MG-A2", "20261217")]
    store.publish_day_list(tmp_path, peer, DAY, confirmed=conflicts_of(tmp_path, peer))
    left: list[store.ExamConflict] = []
    assert store.publish_day_list(tmp_path, mine, DAY, confirmed=[about_a], conflicts=left) == ""
    assert exams(tmp_path) == ["2026-12-18", "2026-12-17"]
    assert left == [store.ExamConflict("0012346", "MG-A2", "2026-12-17", "2026-12-19")]

    stale = store.ExamConflict("0012345", "MG-A1", "2026-12-19", "2026-12-16")  # shown before that change
    row = [batch.Row("0012345", "MG-A1", "20261216")]
    revision = store.read_list(tmp_path, DAY).revision
    assert store.publish_day_list(tmp_path, row, DAY, confirmed=[stale]).startswith("1 " + store.LIST_EXAMS_DIFFER)
    assert exams(tmp_path)[0] == "2026-12-18" and store.read_list(tmp_path, DAY).revision == revision


# ---------------------------------------------------------------- the review window, without Tk


class Var:
    def __init__(self) -> None:
        self.text = ""

    def set(self, text: str) -> None:
        self.text = text

    def get(self) -> str:
        return self.text


class InlineBusy:
    active = False

    def run(self, work, done, fail, failure="", progress=None) -> None:
        done(work())


@pytest.fixture
def run_batch(tmp_path, monkeypatch):
    warnings: list[str] = []
    questions: list[str] = []
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui, "messagebox", SimpleNamespace(
        askokcancel=lambda *a, **k: True,
        askyesno=lambda title, text, **k: questions.append(text) or (
            run.answer(text) if callable(run.answer) else run.answer),
        showwarning=lambda title, text, **k: warnings.append(text)))
    monkeypatch.setattr(batch, "execute", lambda proc, people, progress=None: batch.Run(
        [batch.Outcome(state="none") for _ in people]))

    def run(folder, rows=None, failed=False):
        rows = rows or day_rows()
        window = ui.ReviewWindow.__new__(ui.ReviewWindow)
        window.folder_failed = failed
        window.top = window.preview_window = None
        window.folder, window.busy, window.import_status = folder, InlineBusy(), Var()
        window.import_btn = SimpleNamespace(configure=lambda **k: None)
        window.has_edits = lambda: False
        window.show = lambda *_a: None
        window.reload = lambda **_k: None
        window.ready((rows, batch.patients(rows), (None, "")))
        return warnings, window.import_status.get()

    run.questions, run.answer = questions, False
    return run


def test_batch_query_publishes_the_day_list(run_batch, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    warnings, status = run_batch(nas)
    assert warnings == [] and "本次匯入" in status and "當日名單索引" not in status
    assert len(store.read_list(nas, date.today().isoformat()).entries) == 2


def test_failed_publication_warns_and_keeps_the_local_results(run_batch, tmp_path, monkeypatch) -> None:
    saved = []
    save = review.save_batch
    monkeypatch.setattr(review, "save_batch", lambda *a: saved.append(save(*a)) or saved[-1])
    blocked = tmp_path / "nas"
    blocked.write_text("x")
    warnings, status = run_batch(blocked)
    assert len(warnings) == 1 and "當日名單索引寫入 NAS 共用資料夾失敗" in warnings[0]
    assert "當日名單索引寫入 NAS 共用資料夾失敗" in status and "本次匯入" in status
    assert saved[0]["none"] == 2 and not saved[0]["errors"]


def test_unreachable_shared_folder_is_said_but_a_switched_off_one_is_not(run_batch) -> None:
    warnings, status = run_batch(None)  # switched off by the assistant
    assert warnings == [] and "名單索引" not in status
    warnings, status = run_batch(None, failed=True)
    assert len(warnings) == 1 and store.LIST_NOT_CONNECTED in warnings[0]
    assert "尚未發布" in status and "本次匯入" in status


def test_window_knows_that_connecting_failed() -> None:
    from bridge import prior_window

    class Tasks:
        ok = False

        def run(self, work, done, fail, failure="", progress=None) -> None:
            done(None) if self.ok else fail(failure)

    window = prior_window.PriorWindow.__new__(prior_window.PriorWindow)
    window.location, window.tasks = Var(), Tasks()
    window.review = SimpleNamespace(folder_failed=False, reload=lambda **_k: None, status=Var())
    window.connect("nas", remember=False)
    assert window.folder is None and window.review.folder_failed
    window.tasks.ok = True
    window.connect("nas", remember=False)
    assert window.folder == "nas" and not window.review.folder_failed


@pytest.mark.parametrize("confirmed", [False, True])
def test_window_asks_before_changing_a_listed_exam_day(run_batch, tmp_path, confirmed) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    today = date.today().isoformat()
    run_batch(nas)
    run_batch.answer = confirmed
    warnings, status = run_batch(nas, corrected_rows())
    (question,) = run_batch.questions
    assert "0012345" in question and "2026-12-19 → 2026-12-18" in question
    exam = store.read_list(nas, today).entries[0].exam
    if confirmed:
        assert exam == "2026-12-18" and warnings == [] and "已更新 1 筆檢查日期" in status
    else:
        assert exam == "2026-12-19" and len(warnings) == 1 and "仍為原日期" in warnings[0] and "仍為原日期" in status
    assert not any("0012345" in p.read_text() for p in nas.iterdir())


def test_window_does_not_offer_to_change_a_day_that_has_records(run_batch, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    run_batch(nas)
    finish(nas, day_rows()[0])
    run_batch.answer = True
    warnings, status = run_batch(nas, corrected_rows())
    assert run_batch.questions == [] and len(warnings) == 1
    assert store.LIST_EXAMS_LOCKED in warnings[0] and "MG-A1" in warnings[0]
    assert "程式未更改名單日期" in status and "已更新" not in status
    assert exams(nas, date.today().isoformat())[0] == "2026-12-19"


def test_window_shows_every_conflict_and_changes_only_the_pages_answered_with_yes(run_batch, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    rows = [batch.Row(f"00123{i:02}", f"MG-B{i:03}", "20261219") for i in range(23)]
    run_batch(nas, rows)
    run_batch.answer = lambda text: "第 2 / 3 頁" not in text
    warnings, status = run_batch(nas, later(rows, "20261218"))
    assert len(run_batch.questions) == 3
    assert all(any(r.acc in text for text in run_batch.questions) for r in rows)
    changed = exams(nas, date.today().isoformat())
    assert changed == ["2026-12-18"] * 10 + ["2026-12-19"] * 10 + ["2026-12-18"] * 3
    assert "已更新 13 筆" in status and len(warnings) == 1 and "10 " + store.LIST_EXAMS_DIFFER in warnings[0]


def test_window_asks_again_when_another_computer_changed_the_day_meanwhile(run_batch, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    today = date.today().isoformat()
    run_batch(nas)

    def answer(_text: str) -> bool:
        if len(run_batch.questions) == 1:
            peer = later(day_rows(), "20261217")
            found: list[store.ExamConflict] = []
            store.publish_day_list(nas, peer, today, conflicts=found)
            store.publish_day_list(nas, peer, today, confirmed=found)
            return True
        return False

    run_batch.answer = answer
    warnings, status = run_batch(nas, [batch.Row("0012345", "MG-A1", "20261218"), day_rows()[1]])
    assert len(run_batch.questions) == 2 and "2026-12-17 → 2026-12-18" in run_batch.questions[1]
    assert "MG-A2　2026-12-17 → 2026-12-19" in run_batch.questions[1]
    assert exams(nas, today) == ["2026-12-17"] * 2
    assert len(warnings) == 1 and store.LIST_EXAMS_DIFFER in warnings[0] and "已更新" not in status
