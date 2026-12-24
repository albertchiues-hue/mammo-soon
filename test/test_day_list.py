"""The day's list index is published right after the PACS batch query, and a failure is shown."""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest
from bridge import exam_day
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


def test_nothing_is_published_for_a_corrected_day_before_the_index_has_it(tmp_path) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    corrected = later(day_rows()[:1], "20261218")
    with pytest.raises(exam_day.ExamChanged, match="2026-12-19"):
        finish(tmp_path, corrected[0])
    (conflict,) = conflicts_of(tmp_path, corrected)
    assert not conflict.locked
    assert store.publish_day_list(tmp_path, corrected, DAY, confirmed=[conflict]) == ""
    assert exams(tmp_path) == ["2026-12-18"]
    finish(tmp_path, corrected[0])


def write_unguarded(folder, row: batch.Row) -> None:
    """As an earlier version did: a record without the file that fixes its exam day."""
    case = sync.Case.identify(row.pid, row.acc, row.exam)
    snapshot = sync.Snapshot(case, 1, sync.Result("first"), sync.Completion(sync.ASSISTANTS[0], "2026-12-19T10:00:00"))
    sync._publish(sync._path(folder, case.key, 1), sync._encode(snapshot))


def test_index_follows_the_records_an_earlier_version_left(tmp_path) -> None:
    corrected = later(day_rows()[:1], "20261218")
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    write_unguarded(tmp_path, corrected[0])
    assert conflicts_of(tmp_path, corrected) == [] and exams(tmp_path) == ["2026-12-18"]
    (conflict,) = conflicts_of(tmp_path, day_rows()[:1])
    assert conflict.locked and exams(tmp_path) == ["2026-12-18"]


# ---------------------------------------------------------------- P04: correcting and publishing at once


def during_next_write(monkeypatch, prefix: str, action) -> None:
    """Run `action`, another computer, right before this one creates its next file called `prefix`..."""
    real, done = sync._publish, []

    def publish(target, data, **options) -> None:
        if target.name.startswith(prefix) and not done:
            done.append(True)
            action()
        real(target, data, **options)

    monkeypatch.setattr(sync, "_publish", publish)


def consistent(folder, case: sync.Case) -> bool:
    """The list names the day under which everything published can be read."""
    listed = [sync.Case(e.key, e.exam) for e in store.read_list(folder, DAY).entries if e.key == case.key]
    return sync.scan(folder, listed)[1] == set()


@pytest.mark.parametrize("kind", ["prior", "draft", "ris", "read"])
def test_older_screen_cannot_publish_for_the_day_before_the_correction(tmp_path, kind) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    row, corrected = day_rows()[0], later(day_rows()[:1], "20261218")
    case = sync.Case.identify(row.pid, row.acc, row.exam)  # on the older screen
    store.publish_day_list(tmp_path, corrected, DAY, confirmed=conflicts_of(tmp_path, corrected))
    before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(sync.Conflict, match="2026-12-18"):
        if kind == "prior":
            finish(tmp_path, row)
        elif kind == "draft":
            store.publish_draft(tmp_path, case, prior_base=sync.Snapshot(case), draft_base=0,
                                result=sync.Result("first"), reference=store.Reference(), assistant=sync.ASSISTANTS[0])
        elif kind == "ris":
            store.add_receipt(tmp_path, case, 1, "staging", store.new_op(), base=0)
        else:
            store.add_progress(tmp_path, case, 0, "reading", base=0)
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    finish(tmp_path, corrected[0])


@pytest.mark.parametrize("moment", ["ms-exam-", "ms-list-"])
def test_record_published_while_the_day_is_being_corrected(tmp_path, monkeypatch, moment) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    corrected, outcome = later(day_rows()[:1], "20261218"), []
    asked = conflicts_of(tmp_path, corrected)

    def peer() -> None:
        try:
            outcome.append(finish(tmp_path, day_rows()[0]))
        except sync.Conflict:
            outcome.append(None)

    during_next_write(monkeypatch, moment, peer)
    left: list[store.ExamConflict] = []
    assert store.publish_day_list(tmp_path, corrected, DAY, confirmed=asked, conflicts=left) == ""
    case = sync.Case.identify("0012345", "MG-A1", "20261219")
    assert consistent(tmp_path, case)
    if moment == "ms-exam-":  # the record came first: the day stays and the assistant hears why
        assert outcome == [case] and exams(tmp_path) == ["2026-12-19"] and [c.locked for c in left] == [True]
    else:
        assert outcome == [None] and exams(tmp_path) == ["2026-12-18"] and left == []


@pytest.mark.parametrize("moment", ["ms-exam-", "ms-prior-"])
def test_day_corrected_while_a_record_is_being_published(tmp_path, monkeypatch, moment) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    corrected = later(day_rows()[:1], "20261218")
    asked = conflicts_of(tmp_path, corrected)
    during_next_write(monkeypatch, moment, lambda: store.publish_day_list(
        tmp_path, corrected, DAY, confirmed=asked, conflicts=[]))
    if moment == "ms-exam-":
        with pytest.raises(exam_day.ExamChanged):
            finish(tmp_path, day_rows()[0])
        assert not sync.index(tmp_path) and exams(tmp_path) == ["2026-12-18"]
    else:
        assert consistent(tmp_path, finish(tmp_path, day_rows()[0])) and exams(tmp_path) == ["2026-12-19"]


def test_many_rounds_of_correcting_and_publishing_at_once_never_disagree(tmp_path) -> None:
    for number in range(25):
        folder = tmp_path / str(number)
        folder.mkdir()
        store.publish_day_list(folder, day_rows()[:1], DAY)
        corrected = later(day_rows()[:1], "20261218")
        asked, go = conflicts_of(folder, corrected), threading.Barrier(2)

        def publish() -> None:
            go.wait()
            try:
                finish(folder, day_rows()[0])
            except sync.Conflict:
                pass

        thread = threading.Thread(target=publish)
        thread.start()
        go.wait()
        store.publish_day_list(folder, corrected, DAY, confirmed=asked, conflicts=[])
        thread.join()
        assert consistent(folder, sync.Case.identify("0012345", "MG-A1", "20261219"))
        assert bool(sync.index(folder)) == (exams(folder) == ["2026-12-19"])


def test_listing_that_windows_kept_for_a_while_does_not_hide_a_correction(tmp_path, monkeypatch) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], DAY)
    old, corrected = store.listing(tmp_path), later(day_rows()[:1], "20261218")
    store.publish_day_list(tmp_path, corrected, DAY, confirmed=conflicts_of(tmp_path, corrected))
    monkeypatch.setattr(store, "listing", lambda _folder: old)
    with pytest.raises(exam_day.ExamChanged):
        finish(tmp_path, day_rows()[0])


def test_order_of_an_earlier_list_is_asked_about_too(tmp_path) -> None:
    store.publish_day_list(tmp_path, day_rows()[:1], "2026-12-18")
    corrected = later(day_rows()[:1], "20261217")
    (conflict,) = conflicts_of(tmp_path, corrected)
    assert (conflict.listed, conflict.locked) == ("2026-12-19", False) and exams(tmp_path) == ["2026-12-19"]
    store.publish_day_list(tmp_path, corrected, DAY, confirmed=[conflict])
    assert exams(tmp_path) == ["2026-12-17"]
    finish(tmp_path, corrected[0])


def test_damaged_old_list_and_damaged_record_stop_only_what_depends_on_them(tmp_path) -> None:
    (tmp_path / "ms-list-20261201-00000001.json").write_bytes(b"{")
    assert store.publish_day_list(tmp_path, day_rows(), DAY) == ""
    case = finish(tmp_path, day_rows()[0])
    next(tmp_path.glob("ms-exam-*")).write_bytes(b"{")
    with pytest.raises(ValueError):
        sync.publish(tmp_path, sync.read(tmp_path, case), sync.Result("none"))
    assert store.publish_day_list(tmp_path, day_rows(), DAY) == ""
    finish(tmp_path, day_rows()[1])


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


class Widget:
    """Takes everything a Tk widget is told; what the tests look at is kept."""

    def __init__(self) -> None:
        self.rows, self.options, self.text = {}, {}, ""

    def get_children(self):
        return tuple(self.rows)

    def delete(self, *items) -> None:
        self.text = ""
        for item in items:
            self.rows.pop(item, None)

    def insert(self, _where, text, *, iid=None, tags=(), values=()) -> None:
        if iid is None:
            self.text = text
        else:
            self.rows[iid] = (values[3], *tags)

    def configure(self, **options) -> None:
        self.options.update(options)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: ()


@pytest.fixture
def open_review(tmp_path, monkeypatch):
    """The real reload() and show() of the review window, reading the local records and the NAS."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))

    def open_(folder, view="全部"):
        window = ui.ReviewWindow.__new__(ui.ReviewWindow)
        window.busy, window.shared_folder = InlineBusy(), lambda: folder
        window.sort_col, window.descending, window.index, window.dirty, window.top = None, False, None, False, None
        for name in ("status", "header", "counts", "taken", "manual", "history_note", "warning", "state", "grade",
                     "history", "review_notice", "view"):
            setattr(window, name, Var())
        window.view.set(view)
        window.surgery = window.mastectomy = window.masses = window.history_buttons = {}
        for name in ("cases", "priors", "publish_btn", "state_box", "remove_btn", "result_box", "text", "map"):
            setattr(window, name, Widget())
        window.draw_sites = lambda: None
        window.reload(force=True)
        return window

    return open_


def import_rows(folder, rows) -> list[store.ExamConflict]:
    people = batch.patients(rows)
    review.save_batch(rows, people, [batch.Outcome(state="none") for _ in people])
    return conflicts_of(folder, rows)


def test_review_shows_a_corrected_day_with_records_as_a_conflict_and_the_old_record(open_review, tmp_path) -> None:
    """P03: imported again with another day, the completed order must not end as a damaged one."""
    nas = tmp_path / "nas"
    nas.mkdir()
    import_rows(nas, day_rows())
    finish(nas, day_rows()[0])
    published = {p.name: p.read_bytes() for p in nas.glob("ms-prior-*")}
    corrected = later(day_rows()[:1], "20261218") + day_rows()[1:]
    assert [c.locked for c in import_rows(nas, corrected)] == [True]
    window = open_review(nas)
    labels = {window.records[int(i)].acc: row for i, row in window.cases.rows.items()}
    assert labels == {"MG-A1": ("日期衝突", "warn"), "MG-A2": ("待處理", "")}
    assert "1 筆檢查日期與 NAS 不同，需要人工處理" in window.status.get() and "異常 0　日期衝突 1" in window.counts.get()
    assert window.current.acc == "MG-A2"  # never chosen by itself
    window.show(next(i for i, r in enumerate(window.records) if r.acc == "MG-A1"))
    assert window.current is None and window.publish_btn.options["state"] == "disabled"
    text = window.text.text
    assert all(part in text for part in ("2026-12-18", "2026-12-19", sync.ASSISTANTS[0], "首篩", "人工處理"))
    window.publish()
    assert {p.name: p.read_bytes() for p in nas.glob("ms-prior-*")} == published
    assert [r[0] for r in open_review(nas, "日期衝突").cases.rows.values()] == ["日期衝突"]

    # RIS had the wrong day: imported once more with the old one, the record is as good as before
    assert import_rows(nas, day_rows()) == []
    window = open_review(nas)
    assert sorted(row[0] for row in window.cases.rows.values()) == ["已完成", "待處理"] and not window.moved


def test_review_goes_on_once_the_corrected_day_without_records_is_confirmed(open_review, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    import_rows(nas, day_rows()[:1])
    corrected = later(day_rows()[:1], "20261218")
    asked = import_rows(nas, corrected)
    window = open_review(nas)
    assert [row[0] for row in window.cases.rows.values()] == ["日期衝突"]
    window.show(0)
    assert "重新匯入這張檢單" in window.text.text
    store.publish_day_list(nas, corrected, DAY, confirmed=asked)
    window = open_review(nas)
    assert [row[0] for row in window.cases.rows.values()] == ["待處理"] and window.current.exam == "2026-12-18"


def test_damaged_record_is_still_a_damaged_record(open_review, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    import_rows(nas, day_rows()[:1])
    finish(nas, day_rows()[0])
    next(nas.glob("ms-prior-*")).write_bytes(b"{")
    window = open_review(nas)
    assert [row[0] for row in window.cases.rows.values()] == ["NAS 異常"] and not window.moved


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
