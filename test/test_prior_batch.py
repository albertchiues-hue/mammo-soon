"""Synthetic worklist / PacsBatch output -> prior-sync folder. No PACS, RIS or real data."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import xlrd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as b
from bridge import prior_review as r
from bridge import prior_sync as s


# ------------------------------------------------------------- worklist

class Sheet:
    def __init__(self, *rows):
        self.rows = rows
        self.nrows = len(rows)

    def row(self, i):
        return [SimpleNamespace(value=v, ctype=xlrd.XL_CELL_TEXT if isinstance(v, str)
                                else xlrd.XL_CELL_NUMBER) for v in self.rows[i]]

    def row_values(self, i):
        return list(self.rows[i])


HEAD = ["狀態", "檢查日", "病歷號", "檢單號"]


def test_worklist_rows_and_patients():
    rows = b.rows_from_sheet(Sheet(
        HEAD,
        ["x", "2026-12-15 08:01:02.0", "0012345", "MG-000000000001"],
        ["x", "2026-12-14 09:00:00.0", "0012345", "MG-000000000002"],
        ["x", "2026-12-15 10:00:00.0", 12346.0, "MG-000000000003"],      # numeric ID: skipped
        ["x", "2026-12-15 10:00:00.0", "0012347", "MG-000000000001"],
        ["x", "2026-12-15 10:00:00.0", "0012347", "MG-000000000001"],    # repeated: skipped
        ["x", "", "0012348", "MG-000000000009"],                        # no date: skipped
    ))
    assert rows == [b.Row("0012345", "MG-000000000001", "20261215"),
                    b.Row("0012345", "MG-000000000002", "20261214"),
                    b.Row("0012347", "MG-000000000001", "20261215")]
    assert b.patients(rows) == [("0012345", "20261215"), ("0012347", "20261215")]


def test_optional_study_key():
    rows = b.rows_from_sheet(Sheet(
        [*HEAD, "Study Key"], ["x", "20261215", "00001", "SYN-001", 9876.0],
        ["x", "20261215", "00001", "SYN-002", "9877"]))
    assert [row.study_key for row in rows] == ["9876", "9877"]
    assert "20261215:SYN-001:9876 20261215:SYN-002:9877" in b.stdin_lines(b.patients(rows), rows)


def test_worklist_needs_columns():
    with pytest.raises(ValueError):
        b.rows_from_sheet(Sheet(["病歷號", "檢單號"], ["0012345", "MG-000000000001"]))


def test_stdin_has_ids_only_there():
    assert b.stdin_lines([("0012345", "20261215")]) == "CASE 0 0012345 20261215\nEND\n"


# ------------------------------------------------------------- protocol + publish

def run_batch(lines, people):
    outcomes = [b.Outcome() for _ in people]
    for line in lines:
        b.parse(line, outcomes)
    return outcomes


def b64(text):
    import base64
    return base64.b64encode(text.encode("utf-8")).decode()


IMP = "IMPRESSION:\nBI-RADS 2"


def test_batch_goes_to_local_review_not_shared(tmp_path):
    local, shared = tmp_path / "local", tmp_path / "shared"
    shared.mkdir()
    rows = [b.Row("0012345", "MG-000000000001", "20261215"),
            b.Row("0012345", "MG-000000000002", "20261214"),
            b.Row("0012347", "MG-000000000003", "20261215"),
            b.Row("0012348", "MG-000000000004", "20261215"),
            b.Row("0012349", "MG-000000000005", "20261215")]
    people = b.patients(rows)
    outcomes = run_batch([
        "CASE 0 start",
        f"PRIOR 0 20251201 reported 2 {b64(IMP)}",
        "PRIOR 0 20241130 unread",
        "CASE 0 done 2",
        "CASE 1 start", "CASE 1 done 0",
        "CASE 2 start", "CASE 2 failed CHECK_timeout rows=0",
        # case 3 never reached
        "garbage", "PRIOR 9 20250101 unread",
    ], people)
    assert [o.state for o in outcomes] == ["found", "none", "failed", ""]

    counts = r.save_batch(rows, people, outcomes, b.why, folder=local)
    assert counts == {"found": 2, "none": 1, "failed": 1, "errors": 0}
    assert list(shared.iterdir()) == []                      # nothing shared before review
    records = r.load_all(local)
    assert len(records) == 4 and all(x.status == "pending" for x in records)
    first = next(x for x in records if x.acc == "MG-000000000001")
    assert [(p.taken, p.report, p.grade, p.auto, p.impression) for p in first.priors] == [
        ("2025-12-01", "reported", "2", "2", IMP), ("2024-11-30", "unknown", "", "", "")]
    failed = next(x for x in records if x.acc == "MG-000000000004")
    assert failed.state == "failed" and "0 筆" in failed.reason

    # The assistant corrects the grade and publishes.
    first.priors[0].grade = "3"
    first.priors[0].source = "internal"
    r.publish(first, shared, folder=local)
    snap = s.read(shared, first.case)
    assert snap.result == s.Result("found", (s.Prior("2025-12-01", "internal", "reported", "3"),
                                             s.Prior("2024-11-30", "unknown", "unknown")))
    stored = next(x for x in r.load_all(local) if x.acc == first.acc)
    assert stored.status == "published"
    # The local record keeps the automatic result, not the assistant's edits.
    assert (stored.priors[0].grade, stored.priors[0].source) == ("2", "unknown")

    # An existing shared result is never replaced without asking.
    with pytest.raises(r.Exists) as exists:
        r.publish(first, shared, folder=local)
    assert exists.value.snapshot.revision == 1
    first.priors[0].grade = "2"
    r.publish(first, shared, overwrite=True, folder=local, expected=exists.value.snapshot)
    assert s.read(shared, first.case).revision == 2


def test_review_validation(tmp_path):
    rec = r.Record("0012345", "MG-000000000001", "2026-12-15", "failed",
                   priors=[r.Item("2025-01-01", "reported", "2")])
    with pytest.raises(ValueError):
        rec.result()
    rec.state = "found"
    rec.priors[0].report = "image_only"          # a grade only goes with a report
    assert rec.result().priors[0].grade == ""
    rec.priors[0].taken = "2026-12-15"           # not older than this exam
    with pytest.raises(ValueError):
        rec.result()


def test_purge(tmp_path):
    from datetime import datetime, timedelta
    now = datetime(2026, 12, 15, 12, 0)
    old_pub = r.Record("0012345", "MG-000000000001", "2026-12-15", "none",
                       created=(now - timedelta(days=30)).isoformat(), status="published",
                       published=(now - timedelta(days=8)).isoformat())
    new_pub = r.Record("0012346", "MG-000000000002", "2026-12-15", "none",
                       created=(now - timedelta(days=30)).isoformat(), status="published",
                       published=(now - timedelta(days=6)).isoformat())
    old_pending = r.Record("0012347", "MG-000000000003", "2026-12-15", "none",
                           created=(now - timedelta(days=15)).isoformat())
    new_pending = r.Record("0012348", "MG-000000000004", "2026-12-15", "none",
                           created=(now - timedelta(days=13)).isoformat())
    for rec in (old_pub, new_pub, old_pending, new_pending):
        r.save(rec, tmp_path)
    (tmp_path / "review-junk.tmp").write_text("x")
    assert r.purge(tmp_path, now) == 3
    assert sorted(x.pid for x in r.load_all(tmp_path)) == ["0012346", "0012348"]


def test_grade_and_impression_tokens():
    outcomes = run_batch([f"PRIOR 0 20250101 reported - -", f"PRIOR 0 20240101 reported 4B {b64(IMP)}",
                          "PRIOR 0 20230101 reported 9 !!!", "PRIOR 0 20220101 reported 2",
                          "CASE 0 done 4"], [("0012345", "20261215")])
    assert outcomes[0].priors == [("20250101", "reported", "", ""), ("20240101", "reported", "4B", IMP),
                                  ("20230101", "reported", "", ""), ("20220101", "unknown", "", "")]


class FakeProc:
    def __init__(self, lines):
        from io import StringIO
        self.stdin = StringIO()
        self.stdout = iter(lines)
        self.closed = False
        self.stdin.close = lambda: setattr(self, "closed", True)

    def wait(self, timeout=None):
        return 0


def test_execute_runs_to_done():
    people = [("0012345", "20261215"), ("0012347", "20261215")]
    proc = FakeProc(["CASE 0 start\n", "PRIOR 0 20250101 unread\n", "CASE 0 done 1\n",
                     "CASE 1 start\n", "STOP InvalidOperationException LOCATE_LIST\n", "DONE\n"])
    seen = []
    run = b.execute(proc, people, seen.append)
    assert proc.stdin.getvalue() == "RUN\n" and proc.closed
    assert [o.state for o in run.outcomes] == ["found", ""]
    assert run.stop.endswith("LOCATE_LIST")
    assert seen == ["正在查詢第 1/2 位…", "正在查詢第 2/2 位…"]


def test_execute_clean_finish():
    proc = FakeProc(["CASE 0 start\n", "CASE 0 done 0\n", "DONE\n"])
    run = b.execute(proc, [("0012345", "20261215")])
    assert run.stop == "" and run.outcomes[0].state == "none"


def test_failure_reasons():
    outcomes = run_batch([
        "CASE 0 failed CHECK_timeout rows=0 target_id_rows=0 other_id_rows=0 original_acc_rows=0 xls_acc_found=False box_matches=True",
        "CASE 1 failed CHECK_timeout rows=0 target_id_rows=0 other_id_rows=0",
        "CASE 2 failed CHECK_timeout rows=5 target_id_rows=0 other_id_rows=5",
        "CASE 3 failed CHECK_Rows_107",
        "CASE 4 failed CHECK_stale_list",
    ], [("0012345", "20261215")] * 5)
    assert outcomes[0].reason.startswith("CHECK_timeout rows=0")
    got = b.reasons(outcomes)
    assert got[b.why("CHECK_timeout rows=0")] == 2
    assert got["清單仍顯示其他病人"] == 1
    assert got["讀取清單或報告時畫面改變"] == 1
    assert got["開始時清單已是這位病人，無法確認是新查詢結果"] == 1


def test_review_window_edit_and_publish(tmp_path, monkeypatch):
    import gc
    import time
    from bridge import prior_review_window as ui
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "assistant"))
    s.remember(s.ASSISTANTS[0])
    shared = tmp_path / "shared"
    shared.mkdir()
    rec = r.Record("0012345", "MG-000000000001", "2026-12-15", "found",
                   priors=[r.Item("2025-12-01", "reported", "2", "2", IMP),
                           r.Item("2023-01-01", "unknown"),
                           r.Item("2022-01-01", "reported", impression="Unclear report tail")],
                   created=r._now())
    r.save(rec)
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *a, **k: True)
    root = ui.tk.Tk()
    root.withdraw()
    try:
        win = ui.ReviewWindow(root, lambda: shared)
        deadline = time.monotonic() + 5
        while win.busy.active:
            assert time.monotonic() < deadline
            root.update()
            time.sleep(.005)
        assert len(win.cases.get_children()) == 1
        win.cases.selection_set("0")
        win.pick()
        assert win.text.get("1.0", "end").strip() == IMP     # newest prior selected first
        assert not win.review_notice.get()
        win.priors.selection_set("2")
        win.pick_prior()
        assert "請人工核對" in win.review_notice.get()
        assert win.text.get("1.0", "end").strip() == "Unclear report tail"
        win.priors.selection_set("1")
        win.pick_prior()
        assert not win.review_notice.get()
        assert "未讀到" in win.text.get("1.0", "end")
        assert win.grade.get() == "院外片"
        win.priors.selection_set("0")
        win.pick_prior()
        assert not win.review_notice.get()
        win.grade.set("BI-RADS 3")
        win.apply()
        assert win.dirty and win.current.priors[0].grade == "3"
        assert list(shared.iterdir()) == []                   # still nothing shared
        win.publish()
        deadline = time.monotonic() + 5
        while win.busy.active:
            assert time.monotonic() < deadline
            root.update()
            time.sleep(.005)
        assert "已發布" in win.status.get(), win.status.get()
        snap = s.read(shared, rec.case)
        assert snap.result.priors[0] == s.Prior("2025-12-01", "unknown", "reported", "3")
        assert snap.result.priors[1].label == "院外片"
        assert all("Unclear report tail" not in f.read_text() for f in shared.glob("*.json"))
        stored = r.load_all()[0]
        assert stored.status == "published" and stored.priors[0].grade == "2"
        win.win.destroy()
    finally:
        root.destroy()
        win = None
        gc.collect()   # free Tk variables on this thread (see test_prior_sync)

def test_multiple_orders_for_one_patient(tmp_path):
    rows = [b.Row("0012345", "TEST-01", "20240101"), b.Row("0012345", "TEST-02", "20260101")]
    people = b.patients(rows)
    assert people == [("0012345", "20260101")]
    results = run_batch(["PRIOR 0 20250101 unread", "CASE 0 done 1"], people)
    r.save_batch(rows, people, results, folder=tmp_path)
    assert [(rec.acc, rec.state) for rec in r.load_all(tmp_path)] == [
        ("TEST-01", "none"), ("TEST-02", "found")]
    with pytest.raises(ValueError):
        b.rows_from_sheet(Sheet(HEAD, ["", "20240101", "0012345", "TEST-01"],
                               ["", "20250101", "0012345", "TEST-01"]))


def test_batch_cut_short_or_missing_prior():
    people = [("0012345", "20260101")]
    run = b.execute(FakeProc(["CASE 0 start", "CASE 0 done 1", "DONE"]), people)
    assert run.outcomes[0].state == "failed"
    assert b.execute(FakeProc(["CASE 0 start"]), people).stop


def test_newer_review_or_shared_revision_blocks_stale_confirmation(tmp_path):
    local = tmp_path / "assistant"
    shared = tmp_path / "shared"
    shared.mkdir()
    rec = r.Record("0012345", "TEST-01", "2026-01-01", "none", created="2026-01-01T08:01:00")
    r.save(rec, local)
    initial = s.publish(shared, s.Snapshot(rec.case), s.Result("failed"))
    newer = s.publish(shared, initial, s.Result("found", (s.Prior("2024-01-01", "external", "image_only"),)))
    with pytest.raises(s.Conflict):
        r.publish(rec, shared, overwrite=True, folder=local, expected=initial)
    r.save(r.replace(rec, created="2026-01-01T08:03:00"), local)
    with pytest.raises(s.Conflict):
        r.publish(rec, shared, overwrite=True, folder=local, expected=newer)
    assert s.read(shared, rec.case) == newer
    assert r.load_all(local)[0].status == "pending"

def test_failed_grade_keeps_final_lines_even_for_long_text():
    lines = [str(i) + "x" * 300 for i in range(20)]
    encoded = b64("\r\n".join(lines))
    result = run_batch([f"PRIOR 0 20250101 reported - {encoded}", "CASE 0 done 1"],
                       [("0012345", "20261215")])
    assert result[0].priors[0][3] == "\n".join(lines[-15:])
