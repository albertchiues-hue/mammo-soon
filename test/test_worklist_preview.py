"""Synthetic RIS worklist preview: rules, parsing, selection. No RIS, PACS or real data."""
from pathlib import Path
from types import SimpleNamespace
import gc
import sys
import time

import pytest
import xlrd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as b
from bridge import worklist_preview as p


# ------------------------------------------------------------- rules


def test_keyword_normalization():
    rules = p.Rules(keywords=p.parse_lines("  Mammography \n\n乳\n"))
    assert rules.keywords == ("Mammography", "乳")
    assert p.hit("ＭＡＭＭＯＧＲＡＰＨＹ　(B)", "", rules) == "名稱含「Mammography」"
    assert p.hit("雙側乳房攝影", "", rules) == "名稱含「乳」"
    assert p.hit("下肢血管攝影", "", rules) == ""


def test_codes_are_exact_and_both_reasons_join():
    rules = p.Rules(codes=("33001B",))
    assert p.hit("血管攝影", "33001b", rules) == ""
    assert p.hit("血管攝影", " 33001B ", rules) == "醫令代碼相符"
    assert p.hit("乳房攝影", "33001B", rules) == "名稱含「乳」；醫令代碼相符"
    assert p.hit("乳房攝影", "33001B", rules, use_name=False) == "醫令代碼相符"


def test_rules_round_trip(tmp_path):
    path = tmp_path / "rules.json"
    assert p.load_rules(path) == (p.Rules(), "")
    p.save_rules(p.Rules(("巡迴",), ("A1",)), path)
    assert p.load_rules(path) == (p.Rules(("巡迴",), ("A1",)), "")


def test_bad_rules_file_falls_back(tmp_path):
    path = tmp_path / "rules.json"
    for raw in ("{", '["乳"]', '{"keywords": [1]}'):
        path.write_text(raw, encoding="utf-8")
        rules, notice = p.load_rules(path)
        assert rules == p.Rules() and "預設" in notice


# ------------------------------------------------------------- sheet -> preview


class Sheet:
    def __init__(self, *rows):
        self.rows = rows
        self.nrows = len(rows)

    def row(self, i):
        return [SimpleNamespace(value=v, ctype=xlrd.XL_CELL_TEXT if isinstance(v, str)
                                else xlrd.XL_CELL_NUMBER) for v in self.rows[i]]

    def row_values(self, i):
        return list(self.rows[i])


HEAD = ["列", "檢查日", "病歷號", "檢單號", "醫囑名稱", "檢查別", "醫令代碼"]


def sheet():
    return Sheet(
        HEAD,
        ["", "20261216", "0012345", "MG-000001", "乳房攝影", "MG", "A1"],      # 2
        ["", "20261216", "0012345", "AG-000002", "下肢血管攝影", "XA", "B9"],  # 3 same patient, other order
        ["", "20261216", 12346.0, "MG-000003", "乳房攝影", "MG", "A1"],        # 4 numeric ID
        ["", "", "", "", "", "", ""],                                       # 5 blank: skipped
        ["", "20261216", "0012347", "MG-000004", "巡迴乳攝", "MG", "A1"],      # 6
        ["", "20261216", "0012347", "MG-000004", "巡迴乳攝", "CR", "A1"],      # 7 dup, modality differs
        ["", "20261216", "0012348", "MG-000005", "篩檢", "MG", "A1"],          # 8
        ["", "20261215", "0012348", "MG-000005", "篩檢", "MG", "A1"],          # 9 dup, date differs
        ["", "2026-12-16", "0012349", "MG-000006", "Mammography", "MG", "A1"],  # 10
        ["", "2026-12-16", "0012349", "MG-000006", "Mammography", "MG", "A1"],  # 11 identical dup
    )


@pytest.mark.parametrize("name", ["Spot", "COMPRESSION", "Ｍａｇｎｉｆｉｃａｔｉｏｎ"])
@pytest.mark.parametrize("header", ["醫囑名稱", "Study Description"])
def test_special_views_excluded_only_for_current_order(name, header):
    data = Sheet(
        [*HEAD[:4], header, *HEAD[5:]],
        ["", "20261216", "0012345", "MG-000001", "乳房攝影 " + name, "MG", "A1"],
        ["", "20261215", "0012345", "MG-000002", "乳房攝影", "MG", "A1"],
    )
    sel = p.Selection(p.preview_sheet(data, p.Rules(codes=("A1",))))
    special, normal = sel.preview.entries
    assert special.excluded and not special.hit and special.row is not None
    sel.toggle(special)
    assert not sel.manual
    sel.rematch(p.Rules(keywords=(), codes=("A1",)))
    assert sel.counts() == (1, 1, 0)
    assert sel.chosen() == [normal.row]


@pytest.mark.parametrize("names", [("乳攝", "Spot compression"), ("Spot compression", "乳攝")])
def test_exclude_duplicate_regardless_of_order(names):
    data = Sheet(HEAD, *(["", "20261216", "0012345", "MG-000001", name, "MG", "A1"]
                         for name in names))
    sel = p.Selection(p.preview_sheet(data, p.Rules()))
    entry, = sel.preview.entries
    assert "spot" in entry.excluded and not entry.conflict
    sel.toggle(entry)
    assert sel.chosen() == []


def test_entries_merge_and_hits():
    pv = p.preview_sheet(sheet(), p.Rules())
    assert [e.line for e in pv.entries] == [2, 3, 4, 6, 8, 10]
    by = {e.line: e for e in pv.entries}
    assert by[2].hit == "名稱含「乳」" and by[3].hit == ""
    assert by[6].conflict == "第 6、7 列重複，檢查別不同" and by[6].hit == ""
    assert by[8].row is None and by[8].error == "同一檢單有不同檢查日，請先更正"
    assert by[10].row == b.Row("0012349", "MG-000006", "20261216")


def test_invalid_rows_are_listed_with_reason():
    by = {e.line: e for e in p.preview_sheet(sheet(), p.Rules()).entries}
    assert by[4].row is None
    assert by[4].error == "病歷號或檢單號不是文字格式（可能遺失前導零）"


def test_each_invalid_reason_in_order():
    pv = p.preview_sheet(Sheet(
        ["檢查日", "病歷號", "檢單號", "醫囑名稱"],
        ["20261216", "0012345"],                         # 2 short row
        ["20261216", "12ab", "MG-000001", "乳"],          # 3
        ["20261216", "0000", "MG-000002", "乳"],          # 4 all zeros
        ["20261216", "0012345", "M", "乳"],               # 5
        ["2026-13-40", "0012345", "MG-000003", "乳"],     # 6
        [20261216.0, "0012345", "MG-000004", "乳"],       # 7 numeric date
    ), p.Rules())
    assert [(e.line, e.error) for e in pv.entries] == [
        (2, "缺少欄位"), (3, "病歷號格式不符"), (4, "病歷號格式不符"),
        (5, "檢單號格式不符"), (6, "檢查日無法辨識"), (7, "檢查日無法辨識")]
    assert all(e.row is None and e.hit == "" for e in pv.entries)


def test_duplicate_id_columns_are_rejected():
    with pytest.raises(ValueError, match="唯一的病歷號、檢單號、檢查日"):
        p.preview_sheet(Sheet(["檢查日", "病歷號", "病歷號碼", "檢單號"],
                              ["20261216", "0012345", "0012345", "MG-000001"]), p.Rules())


def test_name_column_fallback_and_missing():
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "檢查名稱"],
                               ["20261216", "0012345", "MG-000001", "乳房攝影"]), p.Rules())
    assert pv.name_header == "檢查名稱" and pv.entries[0].hit == "名稱含「乳」"
    assert pv.notices == ("未找到「醫囑名稱」，改用「檢查名稱」比對。",)
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "醫囑名稱", "醫囑名稱"],
                               ["20261216", "0012345", "MG-000001", "乳", "乳"]), p.Rules())
    assert not pv.use_name and pv.entries[0].hit == ""
    assert "名稱關鍵字預選已停用" in pv.notices[0]


def test_no_rules_and_missing_code_column():
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "醫囑名稱"],
                               ["20261216", "0012345", "MG-000001", "乳房攝影"]),
                         p.Rules(keywords=(), codes=("A1",)))
    assert pv.entries[0].hit == ""
    assert pv.notices == ("未設定名稱關鍵字，名稱預選已停用。", "醫令代碼欄缺少或重複，代碼預選已停用。")


def test_study_key_carried_into_rows():
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "Study Key"],
                               ["20261215", "00001", "SYN-001", 9876.0],
                               ["20261215", "00001", "SYN-002", "9877"]), p.Rules())
    assert [e.row.study_key for e in pv.entries] == ["9876", "9877"]


def test_apply_rules_rematches_without_rereading():
    pv = p.preview_sheet(sheet(), p.Rules())
    again = p.apply_rules(pv, p.Rules(keywords=("血管",)))
    by = {e.line: e for e in again.entries}
    assert by[3].hit == "名稱含「血管」" and by[2].hit == ""
    assert [e.line for e in again.entries] == [e.line for e in pv.entries]


# ------------------------------------------------------------- selection


def entry(line, pid, acc, name, hit=""):
    return p.Entry(line, b.Row(pid, acc, "20261216"), name, "", "", hit=hit)


def test_display_groups_names_without_changing_import_order():
    es = [entry(2, "01001", "A-00001", "乳房攝影", "x"), entry(3, "01002", "A-00002", "血管攝影"),
          entry(4, "01003", "A-00003", ""), entry(5, "01004", "A-00004", "乳房攝影")]
    assert [e.line for e in p.display_order(es)] == [2, 5, 3, 4]


def test_display_groups_names_ignoring_width_and_case():
    es = [entry(2, "01001", "A-00001", "Mammo"), entry(3, "01002", "A-00002", "血管"),
          entry(4, "01003", "A-00003", "ＭＡＭＭＯ")]
    assert [e.line for e in p.display_order(es)] == [2, 4, 3]


def test_chosen_rows_keep_excel_order():
    sel = p.Selection(p.Preview(tuple([entry(2, "01001", "A-00001", "乳", "x"),
                                       entry(3, "01002", "A-00002", "血管"),
                                       entry(4, "01001", "A-00003", "乳", "x")]), "醫囑名稱", True, True))
    sel.toggle(sel.preview.entries[1])
    assert [r.acc for r in sel.chosen()] == ["A-00001", "A-00002", "A-00003"]
    assert sel.counts() == (3, 2, 0)


def test_manual_decisions_survive_rematch_and_views():
    sel = p.Selection(p.preview_sheet(sheet(), p.Rules()))
    by = {e.line: e for e in sel.preview.entries}
    sel.toggle(by[2])        # uncheck a keyword hit
    sel.toggle(by[3])        # add the vessel order by hand
    sel.toggle(by[4])        # invalid: no effect
    sel.rematch(p.Rules(keywords=("乳", "血管")))   # line 2 still hits 乳
    lines = lambda view: [e.line for e in sel.visible(view)]
    assert 2 not in lines("已勾選") and 3 in lines("已勾選") and 4 in lines("未勾選")
    assert lines("全部") == [e.line for e in p.display_order(sel.preview.entries)]
    assert sel.counts() == (1, 1, 3)


def test_nothing_checked_without_hits():
    sel = p.Selection(p.preview_sheet(sheet(), p.Rules(keywords=())))
    assert sel.counts()[0] == 0 and sel.chosen() == []


# ------------------------------------------------------------- windows


def wait(root, window):
    deadline = time.monotonic() + 5
    root.update()
    while window.busy.active:
        assert time.monotonic() < deadline
        time.sleep(.005)
        root.update()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_preview_window_confirm_and_cancel(tmp_path, monkeypatch):
    from bridge import preview_window as ui
    monkeypatch.setattr(p, "rules_path", lambda: tmp_path / "rules.json")
    root = ui.tk.Tk()
    root.withdraw()
    got, cancelled = [], []
    try:
        w = ui.PreviewWindow(root, p.preview_sheet(sheet(), p.Rules(keywords=())), p.Rules(keywords=()),
                             "", got.append, lambda: cancelled.append(True))
        root.update()
        assert str(w.confirm_btn.cget("state")) == "disabled"
        w.toggle("3")
        w.toggle("4")             # 4 is invalid
        w.view.set("已勾選")
        w.redraw()
        assert w.tree.get_children() == ("3",)
        assert w.summary.get() == "已選 1 張檢單、1 位病人；未選 3 張。"   # valid: lines 2, 3, 6, 10
        assert str(w.confirm_btn.cget("state")) == "normal"
        w.keywords.insert("1.0", "乳\n")
        w.rematch()
        assert p.load_rules(tmp_path / "rules.json")[0].keywords == ("乳",)
        w.ok()   # line 2 hits 乳; line 3 kept by hand; line 6 has a conflict; line 10 has no 乳
        assert [r.acc for r in got[0]] == ["MG-000001", "AG-000002"] and not cancelled
        w2 = ui.PreviewWindow(root, p.preview_sheet(sheet(), p.Rules()), p.Rules(), "", got.append,
                              lambda: cancelled.append(True))
        w2.close()
        assert cancelled == [True] and len(got) == 1
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_import_queries_only_checked_orders(tmp_path, monkeypatch):
    from bridge import prior_review_window as rw
    monkeypatch.setattr(p, "rules_path", lambda: tmp_path / "rules.json")
    monkeypatch.setattr(rw.filedialog, "askopenfilename", lambda **kw: str(tmp_path / "list.xls"))
    monkeypatch.setattr(rw.preview, "read_preview", lambda path, rules: p.preview_sheet(sheet(), rules))
    started = []

    def start(people, rows):
        started.append((people, rows))
        raise ValueError("PACS stub")

    monkeypatch.setattr(rw.batch, "start", start)
    root = rw.tk.Tk()
    root.withdraw()
    try:
        w = rw.ReviewWindow(rw.tk.Toplevel(root), lambda: None)
        w.start()
        wait(root, w)
        w.preview_window.close()
        assert not started and "PACS 未動作" in w.import_status.get()
        assert str(w.import_btn.cget("state")) == "normal"
        w.start()
        wait(root, w)
        w.preview_window.ok()
        wait(root, w)
        people, rows = started[0]
        assert [r.acc for r in rows] == ["MG-000001", "MG-000006"]
        assert people == [("0012345", "20261216"), ("0012349", "20261216")]
        assert w.import_status.get() == "PACS stub"
    finally:
        root.destroy()
        w = None
        gc.collect()   # free Tk variables on this thread (see test_prior_sync)


def test_missing_id_column_is_rejected_and_times_are_dropped():
    with pytest.raises(ValueError, match="唯一的病歷號、檢單號、檢查日"):
        p.preview_sheet(Sheet(["病歷號", "檢單號"], ["0012345", "MG-000000000001"]), p.Rules())
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號"],
                               ["2026-12-15 08:01:02.0", "0012345", "MG-000000000001"]), p.Rules())
    assert pv.entries[0].row == b.Row("0012345", "MG-000000000001", "20261215")


def import_window(tmp_path, monkeypatch, start):
    from bridge import prior_review_window as rw
    monkeypatch.setattr(p, "rules_path", lambda: tmp_path / "rules.json")
    monkeypatch.setattr(rw.filedialog, "askopenfilename", lambda **kw: str(tmp_path / "list.xls"))
    monkeypatch.setattr(rw.preview, "read_preview", lambda path, rules: p.preview_sheet(sheet(), rules))
    monkeypatch.setattr(rw.batch, "start", start)
    root = rw.tk.Tk()
    root.withdraw()
    return rw, root


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_failed_pacs_start_brings_back_the_preview_with_manual_checks(tmp_path, monkeypatch):
    started = []

    def start(people, rows):
        started.append(rows)
        raise ValueError("請開啟 G3PACS 查詢畫面")

    rw, root = import_window(tmp_path, monkeypatch, start)
    try:
        w = rw.ReviewWindow(rw.tk.Toplevel(root), lambda: None)
        w.start()
        wait(root, w)
        pw = w.preview_window
        pw.toggle("2")                      # assistant unchecks a preselected order
        pw.ok()
        wait(root, w)
        assert [r.acc for r in started[0]] == ["MG-000006"]
        assert w.import_status.get() == "請開啟 G3PACS 查詢畫面"
        assert w.preview_window is pw and pw.win.winfo_exists() and pw.win.state() != "withdrawn"
        assert [r.acc for r in pw.selection.chosen()] == ["MG-000006"]
        w.start()                           # 開始 again only brings the same preview forward
        assert w.preview_window is pw
    finally:
        root.destroy()
        w = pw = None
        gc.collect()   # free Tk variables on this thread (see test_prior_sync)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_pacs_confirm_cancel_keeps_preview_and_go_closes_it(tmp_path, monkeypatch):
    rw, root = import_window(tmp_path, monkeypatch, lambda people, rows: ("proc", "ready"))
    answers, cancelled = [False, True], []
    monkeypatch.setattr(rw.batch, "side_check", lambda ready, rows: "")
    monkeypatch.setattr(rw.batch, "cancel", cancelled.append)
    monkeypatch.setattr(rw.messagebox, "askokcancel", lambda *a, **kw: answers.pop(0))

    def execute(proc, people, progress):
        raise ValueError("PACS stub stop")

    monkeypatch.setattr(rw.batch, "execute", execute)
    try:
        w = rw.ReviewWindow(rw.tk.Toplevel(root), lambda: None)
        w.start()
        wait(root, w)
        pw = w.preview_window
        pw.ok()
        wait(root, w)
        assert cancelled == ["proc"] and "PACS 未動作" in w.import_status.get()
        assert pw.win.winfo_exists() and pw.win.state() != "withdrawn"
        pw.ok()
        wait(root, w)
        assert w.preview_window is None and not pw.win.winfo_exists()
        assert w.import_status.get() == "PACS stub stop"
    finally:
        root.destroy()
        w = pw = None
        gc.collect()   # free Tk variables on this thread (see test_prior_sync)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_more_than_300_patients_cannot_be_confirmed(tmp_path, monkeypatch):
    from bridge import preview_window as ui
    rows = [["", "20261216", f"{i:07d}", f"MG-{i:06d}", "乳房攝影", "MG", ""] for i in range(1, 302)]
    pv = p.preview_sheet(Sheet(HEAD, *rows), p.Rules())
    root = ui.tk.Tk()
    root.withdraw()
    got = []
    try:
        w = ui.PreviewWindow(root, pv, p.Rules(), "", got.append, lambda: None)
        assert str(w.confirm_btn.cget("state")) == "disabled" and "上限" in w.summary.get()
        w.ok()
        assert not got
        w.toggle("2")
        assert str(w.confirm_btn.cget("state")) == "normal" and "上限" not in w.summary.get()
    finally:
        root.destroy()
