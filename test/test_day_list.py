"""The day's list index is published right after the PACS batch query, and a failure is shown."""

from __future__ import annotations

import logging
import threading
from datetime import date
from types import SimpleNamespace

import pytest
from bridge import handoff_store as store
from bridge import prior_batch as batch
from bridge import prior_review as review
from bridge import prior_review_window as ui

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

    assert store.publish_day_list(tmp_path, corrected_rows(), DAY, update_exams=True) == ""
    after = store.read_list(tmp_path, DAY)
    assert [(e.exam, e.seq, e.batch) for e in after.entries] == [
        ("2026-12-18", 1, 1), ("2026-12-19", 2, 1), ("2026-12-19", 3, 2)]
    assert [e.key for e in after.entries] == [e.key for e in work.entries]
    assert (after.revision, after.batches) == (3, 2)
    assert all((tmp_path / name).read_bytes() == data for name, data in first.items())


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
        askyesno=lambda title, text, **k: questions.append(text) or run.answer,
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
        assert exam == "2026-12-18" and warnings == [] and "日期已更新" in status
    else:
        assert exam == "2026-12-19" and len(warnings) == 1 and "仍為原日期" in warnings[0] and "仍為原日期" in status
    assert not any("0012345" in p.read_text() for p in nas.iterdir())
