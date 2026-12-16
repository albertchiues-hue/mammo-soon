"""Synthetic assistant workflow. No connection to PACS, RIS or hospital storage."""
from datetime import datetime
import gc
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as batch, prior_progress as progress
from bridge import prior_review as review, prior_review_window as ui, prior_sync as sync


def record(i=1, state="none"):
    return review.Record(f"{i:07}", f"SYN-{i:07}", "2026-12-15", state, created=review._now())


def test_prior_insert_order_and_review_copy():
    original = record()
    work = original.for_review(None)
    assert work.state == "first" and original.state == "none"
    work.insert("20220101")
    for n in range(7):
        work.insert(f"20250{n+1}01", f"BI-RADS {n}")
    assert [p.grade for p in work.result().priors] == list("6543210") + [""]
    assert work.result().priors[-1] == sync.Prior("2022-01-01", "external", "image_only")
    for bad in ("20260132", "20261215", "2027-01-01", "2022-01-01"):
        with pytest.raises(ValueError):
            work.insert(bad)
    assert not original.priors and len(work.priors) == 8


def test_first_completion_across_months_and_stations(tmp_path, monkeypatch):
    a, b = sync.ASSISTANTS

    class Clock(datetime):
        month_number = 11

        @classmethod
        def now(cls):
            return cls(2026, cls.month_number, 28, 15, 30)

    monkeypatch.setattr(sync, "datetime", Clock)
    one, two, three, four = (record(i) for i in range(1, 5))
    old = sync.publish(tmp_path, sync.Snapshot(one.case), sync.Result("none"))
    assert not old.completion
    first = sync.publish(tmp_path, old, old.result, assistant=a)
    assert first.revision == 2
    Clock.month_number = 12
    edit = sync.Result("first", masses=("RUO", "LC"))
    changed = sync.publish(tmp_path, first, edit, assistant=b)
    assert changed.completion == first.completion
    assert one.for_review(sync.read(tmp_path, one.case)).result() == edit
    with pytest.raises(sync.Conflict):
        sync.publish(tmp_path, first, old.result, assistant=b)
    with pytest.raises(ValueError):
        sync.publish(tmp_path, sync.Snapshot(two.case), sync.Result("failed"), assistant=b)
    sync.publish(tmp_path, sync.Snapshot(two.case), edit, assistant=b)
    sync.publish(tmp_path, sync.Snapshot(three.case), sync.Result("none"))
    data, errors = sync.scan(tmp_path)
    assert not errors
    assert progress.monthly(data) == {"2026-11": {a: 1, b: 0}, "2026-12": {a: 0, b: 1}}
    rows = [batch.Row(r.pid, r.acc, "20261215") for r in (one, two, three, four)]
    rows.append(batch.Row(one.pid, one.acc, "20261216"))
    assert [v[3] for v in progress.match_rows(rows, data, errors)] == [
        "已完成", "已完成", "未署名", "待處理", "NAS 異常"]
    for file in tmp_path.iterdir():
        assert one.pid not in file.read_text() and one.acc not in file.read_text()
    next(tmp_path.glob("*-00000003.json")).write_bytes(b"{")
    data, errors = sync.scan(tmp_path)
    assert errors == {one.case.key} and one.case.key not in data


@pytest.mark.parametrize("sites", [("RUO", "RUO"), ("bad",)])
def test_invalid_sites(sites):
    with pytest.raises(ValueError):
        sync.Result("first", sites=sites).validate(record().case)


def wait(root, window):
    deadline = time.monotonic() + 5
    root.update()
    while window.busy.active:
        assert time.monotonic() < deadline
        time.sleep(.005)
        root.update()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_review_enter_sort_reimport_and_progress(tmp_path, monkeypatch):
    local, nas = tmp_path / "local", tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    for i, state in enumerate(("none", "failed", "none"), 1):
        review.save(record(i, state))
    root = ui.tk.Tk()
    root.withdraw()
    try:
        win = ui.ReviewWindow(ui.tk.Toplevel(root), lambda: nas)
        wait(root, win)
        assert win.current.state == "first"
        win.publish()
        assert not sync.index(nas)
        win.assistant.set(sync.ASSISTANTS[0])
        win.remember()
        assert sync.assistant() == sync.ASSISTANTS[0]
        win.sort(1)
        win.sort(1)
        assert win.cases.get_children() == ("2", "1", "0")
        win.select("2")
        root.update()
        for year in range(2020, 2024):
            win.taken.set(f"{year}0304")
            assert win.add()
        assert len(win.priors.get_children()) == 3
        assert win.priors.item("0", "values")[0] == "2023-03-04"
        win.surgery["L"].set(True)
        win.masses["RUI"].set(True)
        win.masses["LC"].set(True)
        win.manual.set("BI-RADS 0")
        win.taken.set("20250101")
        win.date_entry.focus_force()
        root.update()
        win.date_entry.event_generate("<Return>")
        win.date_entry.event_generate("<Return>")
        assert not win.busy.active and not sync.index(nas)
        win.date_entry.event_generate("<KeyRelease-Return>")
        win.publish()  # Ignore a second key while saving.
        wait(root, win)
        assert win.current.pid == record(2).pid
        assert win.win.focus_get() == win.cases
        assert not any(v.get() for v in win.masses.values())
        snap = sync.read(nas, record(3).case)
        assert not any(v.get() for v in win.surgery.values())
        assert snap.result.surgery == ("L",)
        assert snap.result.masses == ("RUI", "LC")
        assert len(snap.result.priors) == 5 and snap.result.priors[0].grade == "0"
        win.publish()
        assert "查詢失敗" in win.status.get()
        win.state.set("無舊片")
        win.change_state()
        win.cases.event_generate("<Return>")
        win.cases.event_generate("<KeyRelease-Return>")
        wait(root, win)
        assert win.current.pid == record(1).pid
        win.cases.event_generate("<Return>")
        win.cases.event_generate("<KeyRelease-Return>")
        wait(root, win)
        assert win.current is None
        assert sync.read(nas, record(1).case).result.state == "first"
        assert sync.read(nas, record(2).case).result.state == "none"
        review.save(record(3))  # Local reimport cannot erase completion.
        win.reload()
        wait(root, win)
        win.select(win.cases.get_children()[0])
        root.update()
        assert win.current.result() == snap.result
        win.close()
        other = tmp_path / "physician"
        monkeypatch.setenv("LOCALAPPDATA", str(other))
        assert not sync.assistant()
        stats = progress.ProgressWindow(root, nas)
        wait(root, stats)
        assert "3 份" in stats.summary.get() and not stats.rows
        monkeypatch.setattr(batch, "worklist", lambda path: [record(1), record(4)])
        stats.xls = tmp_path / "synthetic.xls"
        stats.reload()
        wait(root, stats)
        assert [v[3] for v in stats.rows] == ["已完成", "待處理"]
        stats.close()
        from bridge.prior_window import PriorWindow
        physician = PriorWindow(root)
        physician.display(sync.read(nas, record(3).case))
        assert "手術　左乳" in physician.details.get()
        assert "腫塊　右乳內上、左乳中央" in physician.details.get()
        assert sync.ASSISTANTS[0] in physician.details.get()
        assert len(physician.tree.get_children()) == 3 and len(physician.rows) == 5
        physician.clear()
        assert not physician.details.get()
    finally:
        root.destroy()
        win = stats = physician = None
        gc.collect()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_no_advance_on_offline_or_race(tmp_path, monkeypatch):
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    sync.remember(sync.ASSISTANTS[1])
    review.save(record())
    review.save(record(2))
    root = ui.tk.Tk()
    root.withdraw()
    try:
        win = ui.ReviewWindow(ui.tk.Toplevel(root), lambda: nas)
        wait(root, win)
        nas.rename(tmp_path / "offline")
        win.publish()
        wait(root, win)
        assert win.index == "0" and "發布失敗" in win.status.get()
        nas.mkdir()
        peer = sync.publish(nas, sync.Snapshot(record().case), sync.Result("none"),
                            assistant=sync.ASSISTANTS[0])
        win.publish()
        wait(root, win)
        assert win.index == "0" and "已有更新" in win.status.get()
        assert sync.read(nas, record().case) == peer
        assert review.load_all()[0].status == "pending"
        win.close()
    finally:
        root.destroy()
        win = None
        gc.collect()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_unsigned_nas_first_review_and_diagram(tmp_path, monkeypatch):
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    sync.remember(sync.ASSISTANTS[0])
    for rec in (record(1), record(2)):
        review.save(rec)
        sync.publish(nas, sync.Snapshot(rec.case), rec.result())
    prompts = []
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda title, *a, **k: prompts.append(title))
    root = ui.tk.Tk()
    root.withdraw()
    try:
        win = ui.ReviewWindow(ui.tk.Toplevel(root), lambda: nas)
        wait(root, win)
        assert win.current.state == "first"
        for cx, keys in ((120, ("RUO", "RUI", "RLO", "RLI", "RC")),
                         (308, ("LUI", "LUO", "LLI", "LLO", "LC"))):
            for key, (x, y) in zip(keys, [(-31,-31), (31,-31), (-31,31), (31,31), (0,0)]):
                win.map.event_generate("<Button-1>", x=cx+x, y=74+y)
                assert [k for k, v in win.masses.items() if v.get()] == [key]
                win.map.event_generate("<Button-1>", x=cx+x, y=74+y)
                assert not any(v.get() for v in win.masses.values())
        win.map.event_generate("<Button-1>", x=80, y=54)
        win.map.event_generate("<Button-1>", x=308, y=74)
        win.cases.focus_force()
        root.update()
        win.cases.event_generate("<Return>")
        win.cases.event_generate("<KeyRelease-Return>")
        wait(root, win)
        assert not prompts and win.index == "1"
        assert sync.read(nas, record(1).case).result == sync.Result("first", masses=("RUO", "LC"))
        win.select("0")
        root.update()
        assert win.masses["RUO"].get() and win.masses["LC"].get()
        win.publish()
        assert prompts == ["確認更正"]
        assert sync.read(nas, record(1).case).revision == 2
    finally:
        root.destroy()
        win = None
        gc.collect()


def test_legacy_surgery_is_not_a_mass(tmp_path):
    rec = record()
    old = sync.Result("first", sites=("RUO", "RLI", "LC"))
    sync.publish(tmp_path, sync.Snapshot(rec.case), old, assistant=sync.ASSISTANTS[0])
    base = sync.read(tmp_path, rec.case)
    work = rec.for_review(base)
    assert not work.masses and work.surgery == ("R", "L")
    work.masses = ("LUI",)
    work.surgery = ("R",)
    sync.publish(tmp_path, base, work.result())
    new = sync.read(tmp_path, rec.case).result
    assert new.sites == ("RUO", "RLI") and new.masses == ("LUI",)
    assert new.operated_sides == ("R",)
    for bad in (sync.Result("first", surgery=("LC",)), sync.Result("first", masses=("R",))):
        with pytest.raises(ValueError):
            bad.validate(rec.case)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_one_window_import_then_review(tmp_path, monkeypatch):
    """Import and review share one tab: cancel, interruption and a finished
    import all land in the same list, and only Enter reaches the NAS."""
    from bridge import prior_window as main_ui
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    sync.configure(nas)
    sync.remember(sync.ASSISTANTS[0])
    rows = [batch.Row(f"{i:07}", f"SYN-{i:07}", "20261215") for i in (1, 2)]
    calls = []
    answers = {"go": False, "fail": False}
    monkeypatch.setattr(ui.filedialog, "askopenfilename", lambda **k: str(tmp_path / "list.xls"))
    monkeypatch.setattr(batch, "worklist", lambda path: rows)
    monkeypatch.setattr(batch, "start", lambda people: "proc")
    monkeypatch.setattr(batch, "cancel", lambda proc: calls.append("cancel"))
    monkeypatch.setattr(ui.messagebox, "askokcancel", lambda *a, **k: answers["go"])
    monkeypatch.setattr(ui.messagebox, "showwarning", lambda *a, **k: calls.append("warning"))
    monkeypatch.setattr(main_ui.messagebox, "showinfo", lambda *a, **k: calls.append("busy"))
    asked = []
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda title, *a, **k: asked.append(title) or True)
    monkeypatch.setattr(main_ui.messagebox, "askyesno", lambda title, *a, **k: asked.append(title) or True)

    def execute(proc, people, progress):
        progress("正在查詢第 1/2 位…")
        time.sleep(.2)
        if answers["fail"]:
            raise RuntimeError("PACS window closed")
        return batch.Run([batch.Outcome("found", [("20250101", "reported", "2", "IMP")]),
                          batch.Outcome("none")])
    monkeypatch.setattr(batch, "execute", execute)

    root = ui.tk.Tk()
    try:
        app = main_ui.PriorWindow(root, assistant=True)
        tab = app.review
        wait(root, tab)
        assert app.tabs.select() == str(tab.win)
        assert app.folder == nas and not tab.cases.get_children()

        tab.start()                                   # dialog: cancel
        wait(root, tab)
        assert calls == ["cancel"] and "已取消" in tab.import_status.get()

        answers.update(go=True, fail=True)            # PACS stops mid-way
        tab.start()
        wait(root, tab)
        assert "查詢中斷" in tab.import_status.get() and not tab.cases.get_children()

        answers["fail"] = False
        tab.start()
        root.update()
        assert tab.busy.active and app.tabs.instate(["disabled"])   # both tabs paused
        assert app.inputs[0].instate(["disabled"]) and tab.import_btn.instate(["disabled"])
        app.close()                                   # cannot close mid-query
        assert calls[-1] == "busy" and root.winfo_exists()
        wait(root, tab)
        assert "本次匯入：有舊片 1、查無舊片 1" in tab.import_status.get()
        assert "warning" not in calls
        assert len(tab.cases.get_children()) == 2 and tab.current.pid == rows[0].pid
        assert not sync.index(nas)                    # imported, not yet shared

        manual = app.inputs[0]                        # Enter on the manual tab: nothing
        app.tabs.select(1)
        manual.focus_force()
        root.update()
        manual.event_generate("<Return>")
        manual.event_generate("<KeyRelease-Return>")
        root.update()
        assert not tab.busy.active and not sync.index(nas)

        app.tabs.select(0)
        tab.cases.focus_force()
        root.update()
        tab.cases.event_generate("<Return>")
        tab.cases.event_generate("<KeyRelease-Return>")
        wait(root, tab)
        assert len(sync.index(nas)) == 1 and tab.current.pid == rows[1].pid

        tab.taken.set("20240101")                     # unsaved typist edit
        tab.start()
        assert asked == ["放棄修改"]
        wait(root, tab)
        assert not tab.has_edits() and len(sync.index(nas)) == 1
        assert sync.read(nas, record(1).case).completion.assistant == sync.ASSISTANTS[0]
        tab.taken.set("20240101")
        closed = []
        monkeypatch.setattr(root, "destroy", lambda: closed.append(True))
        app.close()
        assert asked == ["放棄修改", "放棄修改"] and closed
    finally:
        ui.tk.Tk.destroy(root)
        app = tab = None
        gc.collect()
