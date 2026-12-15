"""Synthetic worklist / PacsBatch output -> prior-sync folder. No PACS, RIS or real data."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import xlrd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as b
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
    assert b.patients(rows) == [("0012345", "20261214"), ("0012347", "20261215")]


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


def test_parse_and_publish(tmp_path):
    rows = [b.Row("0012345", "MG-000000000001", "20261215"),
            b.Row("0012345", "MG-000000000002", "20261214"),
            b.Row("0012347", "MG-000000000003", "20261215"),
            b.Row("0012348", "MG-000000000004", "20261215"),
            b.Row("0012349", "MG-000000000005", "20261215")]
    people = b.patients(rows)
    outcomes = run_batch([
        "CASE 0 start",
        "PRIOR 0 20251201 reported 2",
        "PRIOR 0 20241130 unread",
        "CASE 0 done 2",
        "CASE 1 start", "CASE 1 done 0",
        "CASE 2 start", "CASE 2 failed CHECK_QueryFor_1",
        # case 3 never reached
        "garbage", "PRIOR 9 20250101 unread",
    ], people)
    assert [o.state for o in outcomes] == ["found", "none", "failed", ""]

    tally = b.publish_all(tmp_path, rows, people, outcomes)
    assert (tally.found, tally.none, tally.failed, tally.kept, tally.errors, tally.graded) == (2, 1, 1, 0, 0, 2)
    snap = s.read(tmp_path, s.Case.identify("0012345", "MG-000000000001", "20261215"))
    assert snap.result == s.Result("found", (s.Prior("2025-12-01", "unknown", "reported", "2"),
                                             s.Prior("2024-11-30", "unknown", "unknown")))
    none = s.read(tmp_path, s.Case.identify("0012347", "MG-000000000003", "20261215"))
    assert none.result == s.Result("none")
    failed = s.read(tmp_path, s.Case.identify("0012348", "MG-000000000004", "20261215"))
    assert failed.result == s.Result("failed")
    unreached = s.read(tmp_path, s.Case.identify("0012349", "MG-000000000005", "20261215"))
    assert unreached.result is None

    # A second run never overwrites what is already there (e.g. manual edits).
    again = b.publish_all(tmp_path, rows, people, outcomes)
    assert again.kept == 4 and again.found == 0

    # ...except an earlier "query failed", which a later success replaces.
    retry = run_batch(["CASE 2 start", "CASE 2 done 0"], people)
    third = b.publish_all(tmp_path, rows, people, retry)
    assert third.none == 1 and third.kept == 0
    assert s.read(tmp_path, s.Case.identify("0012348", "MG-000000000004", "20261215")).result == s.Result("none")


def test_grade_token():
    outcomes = run_batch(["PRIOR 0 20250101 reported -", "PRIOR 0 20240101 reported 4B",
                          "PRIOR 0 20230101 reported 9", "PRIOR 0 20220101 reported",
                          "CASE 0 done 4"], [("0012345", "20261215")])
    assert outcomes[0].priors == [("20250101", "reported", ""), ("20240101", "reported", "4B"),
                                  ("20230101", "reported", ""), ("20220101", "unknown", "")]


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
