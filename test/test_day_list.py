"""The day's list index is published right after the PACS batch query, and a failure is shown."""

from __future__ import annotations

import logging
import threading
from datetime import date
from types import SimpleNamespace

import pytest
from bridge import exam_day
from bridge import handoff_store as store
from bridge import prior_batch as batch
from bridge import prior_progress as progress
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
    assert len(list(tmp_path.glob("ms-list-*"))) == 1 and len(list(tmp_path.glob("ms-exam-*"))) == 2
    assert len(store.read_list(tmp_path, DAY).entries) == 2
    for path in tmp_path.iterdir():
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


# ---------------------------------------------------------------- one exam day per order, for good


def exams(folder, day: str = DAY) -> list[str]:
    return [e.exam for e in store.read_list(folder, day).entries]


def files(folder) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def later(rows: list[batch.Row], exam: str) -> list[batch.Row]:
    return [batch.Row(r.pid, r.acc, exam) for r in rows]


def write(folder, row: batch.Row, kind: str = "prior") -> sync.Case:
    """What the screens publish about an order, under the exam day of `row`."""
    case = sync.Case.identify(row.pid, row.acc, row.exam)
    if kind == "prior":
        sync.publish(folder, sync.Snapshot(case), sync.Result("first"), assistant=sync.ASSISTANTS[0])
    elif kind == "draft":
        store.publish_draft(folder, case, prior_base=sync.Snapshot(case), draft_base=0, result=sync.Result("first"),
                            reference=store.Reference(), assistant=sync.ASSISTANTS[0])
    elif kind == "ris":
        store.add_receipt(folder, case, 1, "staging", store.new_op(), base=0)
    else:
        store.add_progress(folder, case, 0, "reading", base=0)
    return case


def write_unguarded(folder, row: batch.Row) -> sync.Case:
    """As an earlier version did: a record without the file that fixes its exam day."""
    case = sync.Case.identify(row.pid, row.acc, row.exam)
    snapshot = sync.Snapshot(case, 1, sync.Result("first"), sync.Completion(sync.ASSISTANTS[0], "2026-12-19T10:00:00"))
    sync._publish(sync._path(folder, case.key, 1), sync._encode(snapshot))
    return case


def list_unguarded(folder, rows: list[batch.Row], day: str = DAY) -> None:
    """As an earlier version did: a list whose orders have no registered exam day."""
    work = store.merge_list(None, day, [sync.Case.identify(r.pid, r.acc, r.exam) for r in rows])
    sync._publish(store._list_path(folder, day, 1), store._encode_list(work))


def days_known(folder, row: batch.Row) -> set[str]:
    """Every exam day that anything in the folder names for this order."""
    case = sync.Case.identify(row.pid, row.acc, "20000101")
    problem = exam_day.problems(folder, [case]).get(case.key)
    return {day for day, _ in problem.known} if problem else set()


ONE = day_rows()[:1]
OTHER = [batch.Row("0012345", "MG-A1", "20261218")]


def says_anomaly(warning: str) -> bool:
    return all(part in warning for part in ("1 " + store.EXAMS_DIFFER, "資料異常", "人工檢查", "MG-A1",
                                            "2026-12-18", "2026-12-19"))


@pytest.mark.parametrize("left", ["list", "earlier list", "unguarded list", "prior", "draft", "ris", "read",
                                  "unguarded prior"])
def test_second_exam_day_is_an_anomaly_wherever_the_first_one_is_from(tmp_path, left) -> None:
    """TC: the same order never has two exam days. Nothing is written for the second one, nothing that is
    there changes, and no path calls it a success: not the list, not any record, not the lookup."""
    if left == "list":
        assert store.publish_day_list(tmp_path, ONE, DAY) == ""
    elif left == "earlier list":
        assert store.publish_day_list(tmp_path, ONE, "2026-12-18") == ""
    elif left == "unguarded list":
        list_unguarded(tmp_path, ONE)
    elif left == "unguarded prior":
        write_unguarded(tmp_path, ONE[0])
    else:
        write(tmp_path, ONE[0], left)
    before = files(tmp_path)
    assert says_anomaly(store.publish_day_list(tmp_path, OTHER, DAY))
    assert says_anomaly(store.publish_day_list(tmp_path, OTHER, "2026-12-20"))
    for kind in ("prior", "draft", "ris", "read"):
        with pytest.raises((sync.Conflict, store.Conflict)) as refused:
            write(tmp_path, OTHER[0], kind)
        if kind != left:  # the same kind is refused for its revision already
            assert "資料異常" in str(refused.value) and "2026-12-19（" in str(refused.value)
    assert files(tmp_path) == before


def test_orders_next_to_an_anomaly_are_listed(tmp_path) -> None:
    store.publish_day_list(tmp_path, day_rows(), DAY)
    first = files(tmp_path)
    warning = store.publish_day_list(tmp_path, [*OTHER, batch.Row("0012347", "MG-A3", "20261219")], DAY)
    assert says_anomaly(warning) and "MG-A2" not in warning and "MG-A3" not in warning
    work = store.read_list(tmp_path, DAY)
    assert [(e.exam, e.seq, e.batch) for e in work.entries] == [
        ("2026-12-19", 1, 1), ("2026-12-19", 2, 1), ("2026-12-19", 3, 2)]
    assert first.items() <= files(tmp_path).items()


def test_there_is_no_way_to_change_an_exam_day() -> None:
    import inspect

    assert list(inspect.signature(store.publish_day_list).parameters) == ["folder", "rows", "day"]
    assert not hasattr(ui.ReviewWindow, "confirm_exams") and not hasattr(exam_day, "correct")


def test_many_anomalies_are_counted_and_do_not_fill_the_screen(tmp_path) -> None:
    rows = [batch.Row(f"00123{i:02}", f"MG-B{i:03}", "20261219") for i in range(23)]
    store.publish_day_list(tmp_path, rows, DAY)
    warning = store.publish_day_list(tmp_path, later(rows, "20261218"), DAY)
    assert warning.startswith("23 " + store.EXAMS_DIFFER) and "其餘 3 筆請見審核清單" in warning
    assert len(warning.splitlines()) == 22


def test_same_order_twice_with_two_days_in_one_import_is_not_listed_at_all(tmp_path) -> None:
    assert says_anomaly(store.publish_day_list(tmp_path, ONE + OTHER, DAY))
    assert not list(tmp_path.iterdir())


def test_unchanged_result_is_no_success_when_the_exam_day_is_contradicted(tmp_path) -> None:
    """The early return for "nothing to write" comes after the exam day was judged, not before."""
    case = write_unguarded(tmp_path, ONE[0])
    list_unguarded(tmp_path, OTHER)
    snapshot = sync.read(tmp_path, case)
    with pytest.raises(exam_day.ExamChanged):
        sync.publish(tmp_path, snapshot, snapshot.result)


def test_failed_record_leaves_only_a_registered_day(tmp_path, monkeypatch) -> None:
    """Q06: the day is registered first, then the NAS goes away. That is no record: the same day can still
    be published, another one is an anomaly, and nobody is told that a completion exists."""
    real = sync._publish

    def publish(target, data, **options) -> None:
        if target.name.startswith("ms-prior-"):
            raise OSError("NAS gone")
        real(target, data, **options)

    monkeypatch.setattr(sync, "_publish", publish)
    with pytest.raises(OSError, match="NAS gone"):
        write(tmp_path, ONE[0])
    monkeypatch.setattr(sync, "_publish", real)
    assert [name[:8] for name in files(tmp_path)] == ["ms-exam-"]
    problem, = exam_day.problems(tmp_path, [sync.Case.identify("0012345", "MG-A1", "20261218")]).values()
    assert problem.differs and not problem.recorded and problem.sources() == "2026-12-19（日期登記）"
    text = ui.describe_problem(review.Record("0012345", "MG-A1", "2026-12-18", "first"), problem)
    assert "只有日期登記或名單，未找到已發布的舊片完成紀錄" in text and "更新" not in text
    assert says_anomaly(store.publish_day_list(tmp_path, OTHER, DAY))
    write(tmp_path, ONE[0])
    assert store.publish_day_list(tmp_path, ONE, DAY) == ""


# ---------------------------------------------------------------- damaged data


@pytest.mark.parametrize("target", ["ms-exam-", "ms-prior-"])
@pytest.mark.parametrize("rows", [ONE, OTHER])
def test_order_with_damaged_data_is_never_reported_as_listed(tmp_path, target, rows) -> None:
    """Q05: nobody can tell which exam day the damaged file named, so a list for it is no success."""
    write(tmp_path, ONE[0])
    next(tmp_path.glob(target + "*")).write_bytes(b"{")
    before = files(tmp_path)
    warning = store.publish_day_list(tmp_path, [*rows, day_rows()[1]], "2026-12-20")
    assert "資料異常" in warning and "MG-A1" in warning and "MG-A2" not in warning
    assert before.items() <= files(tmp_path).items()
    assert [e.key for e in store.read_list(tmp_path, "2026-12-20").entries] == [
        sync.Case.identify("0012346", "MG-A2", "20261219").key]
    for kind in ("prior", "draft", "ris", "read"):
        with pytest.raises(ValueError, match="資料異常"):
            write(tmp_path, rows[0], kind)


def test_day_registered_as_damaged_is_seen_by_the_race_for_it(tmp_path, monkeypatch) -> None:
    """The damaged file is there only after the check: creating it fails, and that is no agreement."""
    case = sync.Case.identify("0012345", "MG-A1", "20261219")
    during_next_write(monkeypatch, "ms-exam-", lambda: exam_day._path(tmp_path, case.key).write_bytes(b"{"))
    warning = store.publish_day_list(tmp_path, ONE, DAY)
    assert "1 " + store.EXAMS_UNREADABLE in warning and not list(tmp_path.glob("ms-list-*"))


def test_damaged_old_list_does_not_stop_todays_work(tmp_path) -> None:
    (tmp_path / "ms-list-20261201-00000001.json").write_bytes(b"{")
    assert store.publish_day_list(tmp_path, day_rows(), DAY) == ""
    write(tmp_path, ONE[0])


# ---------------------------------------------------------------- two computers at once


def during_next_write(monkeypatch, prefix: str, action) -> None:
    """Run `action`, another computer, right before this one creates its next file called `prefix`..."""
    real, done = sync._publish, []

    def publish(target, data, **options) -> None:
        if target.name.startswith(prefix) and not done:
            done.append(True)
            action()
        real(target, data, **options)

    monkeypatch.setattr(sync, "_publish", publish)


def attempt(folder, rows, kind) -> bool:
    """Whether this computer is told that it succeeded."""
    if kind == "list":
        return store.publish_day_list(folder, rows, DAY) == ""
    try:
        write(folder, rows[0], kind)
        return True
    except (sync.Conflict, FileExistsError):
        return False


KINDS = ["list", "prior", "draft", "ris", "read"]


@pytest.mark.parametrize("peer", KINDS)
@pytest.mark.parametrize("mine", KINDS)
def test_two_computers_cannot_both_succeed_with_two_exam_days(tmp_path, monkeypatch, mine, peer) -> None:
    """Q04: the first list and the first record of an order, at the same moment, in every combination and
    with the other computer coming before each of the files that this one creates."""
    prefix = {"list": "ms-list-"}.get(mine, f"ms-{mine}-")
    for moment in ("ms-exam-", prefix):
        folder = tmp_path / moment
        folder.mkdir()
        said = []
        with monkeypatch.context() as patch:
            during_next_write(patch, moment, lambda: said.append(attempt(folder, OTHER, peer)))
            said.append(attempt(folder, ONE, mine))
        assert sorted(said) == [False, True]
        assert len(days_known(folder, ONE[0])) == 1


def test_many_rounds_of_listing_and_publishing_at_once_never_disagree(tmp_path) -> None:
    for number in range(40):
        folder = tmp_path / str(number)
        folder.mkdir()
        go, said = threading.Barrier(2), {}

        def run(name, rows, kind) -> None:
            go.wait()
            said[name] = attempt(folder, rows, kind)

        threads = [threading.Thread(target=run, args=("list", ONE, "list")),
                   threading.Thread(target=run, args=("record", OTHER, KINDS[1 + number % 4]))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sorted(said.values()) == [False, True] and len(days_known(folder, ONE[0])) == 1


def test_listing_that_windows_kept_for_a_while_does_not_hide_another_day(tmp_path, monkeypatch) -> None:
    old = store.listing(tmp_path)
    store.publish_day_list(tmp_path, OTHER, DAY)
    monkeypatch.setattr(store, "listing", lambda _folder: old)
    with pytest.raises(exam_day.ExamChanged):
        write(tmp_path, ONE[0])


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
    monkeypatch.setattr(review, "save_batch", lambda *a, **k: saved.append(save(*a, **k)) or saved[-1])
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


def test_window_warns_about_an_anomaly_and_offers_no_change(run_batch, tmp_path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    run_batch(nas)
    before = files(nas)
    warnings, status = run_batch(nas, [*OTHER, day_rows()[1]])
    (warning,) = warnings
    assert run_batch.questions == [] and files(nas) == before
    assert says_anomaly(warning) and "資料異常" in status and "已更新" not in status + warning
    assert "0012345" not in status and "MG-A1" not in status


@pytest.mark.parametrize("shared", [True, False])
def test_anomaly_that_only_this_computer_knows_is_shown_too(run_batch, tmp_path, shared) -> None:
    """The first import never reached the NAS. The second one must neither replace the local record nor
    put its own exam day on the NAS list as if nothing were wrong."""
    nas = tmp_path / "nas"
    nas.mkdir()
    run_batch(None, ONE)
    warnings, _ = run_batch(nas if shared else None, OTHER)
    assert len(warnings) == 1 and says_anomaly(warnings[0]) and "本機匯入紀錄" in warnings[0]
    assert not list(nas.iterdir())
    (record,) = review.load_all()
    assert (record.exam, record.other_exams) == ("2026-12-19", ("2026-12-18",))


def test_second_exam_day_is_kept_in_mind_when_the_query_stopped_before_it(run_batch, monkeypatch) -> None:
    run_batch(None, ONE)
    monkeypatch.setattr(batch, "execute", lambda proc, people, progress=None: batch.Run([batch.Outcome()], "stopped"))
    run_batch(None, OTHER)
    assert review.load_all()[0].other_exams == ("2026-12-18",)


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


def import_rows(folder, rows) -> str:
    """As the window does it after the PACS query."""
    people = batch.patients(rows)
    review.save_batch(rows, people, [batch.Outcome(state="none") for _ in people])
    return store.publish_day_list(folder, rows, DAY)


@pytest.fixture
def nas(tmp_path):
    folder = tmp_path / "nas"
    folder.mkdir()
    return folder


def in_progress_window(folder) -> dict[str, tuple]:
    records = review.load_all()
    return {row[2]: row for row in progress.match_rows(records, *review.check(folder, records))}


def test_review_shows_the_anomaly_and_the_old_record_and_publishes_nothing(open_review, nas) -> None:
    import_rows(nas, day_rows()[1:])
    write(nas, ONE[0])  # by another computer
    published = files(nas)
    assert says_anomaly(import_rows(nas, OTHER))
    window = open_review(nas)
    labels = {window.records[int(i)].acc: row for i, row in window.cases.rows.items()}
    assert labels == {"MG-A1": ("日期衝突", "warn"), "MG-A2": ("待處理", "")}
    assert "1 筆檢單的檢查日期不一致（資料異常）" in window.status.get() and "異常 0　日期衝突 1" in window.counts.get()
    assert window.current.acc == "MG-A2"  # never chosen by itself
    window.show(next(i for i, r in enumerate(window.records) if r.acc == "MG-A1"))
    assert window.current is None and window.publish_btn.options["state"] == "disabled"
    text = window.text.text
    assert all(part in text for part in ("2026-12-18", "2026-12-19", sync.ASSISTANTS[0], "首篩", "人工檢查"))
    assert "更新日期" not in text and "重新匯入這張檢單" not in text
    window.publish()
    assert files(nas) == published
    assert [r[0] for r in open_review(nas, "日期衝突").cases.rows.values()] == ["日期衝突"]


@pytest.mark.parametrize("left", ["list", "earlier list", "unguarded list", "draft", "ris", "read", "prior",
                                  "unguarded prior", "exam"])
def test_both_windows_show_the_same_order_as_an_anomaly(open_review, nas, left) -> None:
    """Q07: whatever names the other exam day, the order looks neither pending nor finished in either."""
    if left == "exam":
        exam_day.register(nas, sync.Case.identify("0012345", "MG-A1", "20261219"))
    elif left == "unguarded list":
        list_unguarded(nas, ONE)
    elif left == "unguarded prior":
        write_unguarded(nas, ONE[0])
    elif "list" in left:
        store.publish_day_list(nas, ONE, DAY if left == "list" else "2026-12-18")
    else:
        write(nas, ONE[0], left)
    import_rows(nas, OTHER)
    window = open_review(nas)
    assert [row[0] for row in window.cases.rows.values()] == ["日期衝突"]
    window.show(0)
    assert window.current is None and ("只有日期登記或名單" in window.text.text) == (left in ("exam",) or "list" in left)
    assert in_progress_window(nas)["MG-A1"][3] == progress.DAY_MOVED


def test_finished_order_is_no_success_when_a_list_names_another_day(open_review, nas) -> None:
    """The completion fits the local record, so only the list shows that something is wrong."""
    import_rows(None, ONE)
    write_unguarded(nas, ONE[0])
    list_unguarded(nas, OTHER)
    window = open_review(nas)
    assert [row[0] for row in window.cases.rows.values()] == ["日期衝突"] and "已完成 0" in window.counts.get()
    assert in_progress_window(nas)["MG-A1"][3] == progress.DAY_MOVED


def test_order_imported_with_two_days_is_an_anomaly_until_the_first_one_is_imported_again(open_review, nas) -> None:
    import_rows(nas, ONE)
    write(nas, ONE[0])
    assert says_anomaly(import_rows(nas, OTHER))
    assert [row[0] for row in open_review(nas).cases.rows.values()] == ["日期衝突"]
    assert in_progress_window(nas)["MG-A1"][3] == progress.DAY_MOVED
    record, = review.load_all()
    with pytest.raises(exam_day.ExamChanged):
        review.publish(record, nas, assistant=sync.ASSISTANTS[0])
    assert import_rows(nas, ONE) == ""
    assert [row[0] for row in open_review(nas).cases.rows.values()] == ["已完成"]
    assert in_progress_window(nas)["MG-A1"][3] == "已完成"


@pytest.mark.parametrize("target", ["ms-exam-", "ms-prior-"])
def test_damaged_data_is_shown_as_damaged_in_both_windows(open_review, nas, target) -> None:
    import_rows(nas, ONE)
    write(nas, ONE[0])
    next(nas.glob(target + "*")).write_bytes(b"{")
    window = open_review(nas)
    assert [row[0] for row in window.cases.rows.values()] == ["NAS 異常"] and not window.moved
    assert in_progress_window(nas)["MG-A1"][3] == progress.NAS_ERROR


def test_window_opened_before_the_other_day_turned_up_cannot_publish(open_review, nas) -> None:
    import_rows(None, ONE)
    record, = review.load_all()
    store.publish_day_list(nas, OTHER, DAY)
    with pytest.raises(exam_day.ExamChanged, match="資料異常"):
        review.publish(record, nas, assistant=sync.ASSISTANTS[0])
    assert not list(nas.glob("ms-prior-*"))
