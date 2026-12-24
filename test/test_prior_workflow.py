"""Synthetic assistant workflow. No connection to PACS, RIS or hospital storage."""
from dataclasses import replace
from datetime import datetime
import gc
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import handoff_store as store, prior_batch as batch, prior_progress as progress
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
        "已完成", "已完成", "未署名", "待處理", "日期衝突"]
    for file in tmp_path.iterdir():
        assert one.pid not in file.read_text() and one.acc not in file.read_text()
    next(tmp_path.glob("*-00000003.json")).write_bytes(b"{")
    data, errors = sync.scan(tmp_path)
    assert errors == {one.case.key} and one.case.key not in data


def test_one_order_under_two_accessions_counts_once(tmp_path):
    a, b = sync.ASSISTANTS
    order = sync.Case.identify("0012345", "Mg-0001", "2026-12-19")
    pacs = sync.Case.identify("0012345", "Mg-0001001", "2026-12-19")

    def snap(case, who, at):
        return sync.Snapshot(case, 1, sync.Result("first"), sync.Completion(who, at) if who else None)

    first, later = snap(pacs, a, "2026-11-28T15:30:00"), snap(order, b, "2026-12-01T08:00:00")
    store.link(tmp_path, pacs, order)
    data = {pacs.key: first, order.key: later}
    totals = progress.one_per_order(tmp_path, data)
    assert progress.monthly(totals) == {"2026-11": {a: 1, b: 0}}
    # The list has the PACS accession, only the draft is signed.
    for data in ({order.key: later}, {order.key: later, pacs.key: snap(pacs, "", "")}):
        assert progress.monthly(progress.one_per_order(tmp_path, data)) == {"2026-12": {a: 0, b: 1}}


def test_progress_list_shows_an_order_the_same_under_both_accessions(tmp_path):
    order = sync.Case.identify("0012345", "Mg-0001", "2026-12-19")
    pacs = sync.Case.identify("0012345", "Mg-0001001", "2026-12-19")
    listed = [replace(record(), pid="0012345", acc=acc, exam="2026-12-19") for acc in ("Mg-0001001", "Mg-0001")]
    store.link(tmp_path, pacs, order)
    sync.publish(tmp_path, sync.Snapshot(order), sync.Result("first"), assistant=sync.ASSISTANTS[0])
    assert [r[3] for r in progress.match_rows(listed, *review.check(tmp_path, listed))] == ["已完成", "已完成"]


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


def press(root, widget, sequence):
    """Send a key to `widget`. Tk drops key events while another application
    holds the Windows keyboard focus, so take it back first."""
    deadline = time.monotonic() + 2
    while True:
        widget.focus_force()
        root.update()
        if root.focus_get() is not None:
            break
        assert time.monotonic() < deadline, "test window could not get the keyboard focus"
        time.sleep(.02)
    widget.event_generate(sequence)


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
        assert win.history_buttons["surgery", "L"].winfo_height() >= 33
        win.history_buttons["surgery", "L"].invoke()
        assert win.surgery["L"].get() and not win.mastectomy["L"].get()
        win.history_buttons["mastectomy", "R"].invoke()
        assert win.mastectomy["R"].get() and not win.surgery["R"].get()
        win.masses["RUI"].set(True)
        win.masses["LC"].set(True)
        win.manual.set("BI-RADS 0")
        win.taken.set("20250101")
        press(root, win.date_entry, "<Return>")
        press(root, win.date_entry, "<Return>")
        assert not win.busy.active and not sync.index(nas)
        press(root, win.date_entry, "<KeyRelease-Return>")
        win.publish()  # Ignore a second key while saving.
        wait(root, win)
        assert win.current.pid == record(2).pid
        # The window's own focus target; Windows may give the system focus elsewhere.
        assert win.win.focus_lastfor() == win.cases
        assert not any(v.get() for v in win.masses.values())
        snap = sync.read(nas, record(3).case)
        assert not any(v.get() for v in win.surgery.values())
        assert snap.result.surgery == ("L",)
        assert snap.result.mastectomy == ("R",)
        assert not any(v.get() for v in win.mastectomy.values())
        assert snap.result.masses == ("RUI", "LC")
        assert len(snap.result.priors) == 5 and snap.result.priors[0].grade == "0"
        win.publish()
        assert "查詢失敗" in win.status.get()
        win.state.set("無舊片")
        win.change_state()
        press(root, win.cases, "<Return>")
        press(root, win.cases, "<KeyRelease-Return>")
        wait(root, win)
        assert win.current.pid == record(1).pid
        press(root, win.cases, "<Return>")
        press(root, win.cases, "<KeyRelease-Return>")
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
        assert not hasattr(stats, "choose") and stats.source.get() == "本機審核名單"
        stats.close()
    finally:
        root.destroy()
        win = stats = None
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
        rec.study_key = str(1000 + int(rec.pid))
        if rec.pid == record(1).pid:
            rec.images = ui.prior_images.Images(rec.study_key, 1, 0)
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
        assert win.mastectomy["L"].get() and "預選左乳切除" in win.history_note.get()
        assert not win.surgery["L"].get()
        win.history_buttons["mastectomy", "L"].invoke()
        assert not win.mastectomy["L"].get()
        for cx, keys in ((120, ("RUO", "RUI", "RLO", "RLI", "RC")),
                         (308, ("LUI", "LUO", "LLI", "LLO", "LC"))):
            for key, (x, y) in zip(keys, [(-31,-31), (31,-31), (-31,31), (31,31), (0,0)]):
                win.map.event_generate("<Button-1>", x=cx+x, y=74+y)
                assert [k for k, v in win.masses.items() if v.get()] == [key]
                win.map.event_generate("<Button-1>", x=cx+x, y=74+y)
                assert not any(v.get() for v in win.masses.values())
        win.map.event_generate("<Button-1>", x=80, y=54)
        win.map.event_generate("<Button-1>", x=308, y=74)
        press(root, win.cases, "<Return>")
        press(root, win.cases, "<KeyRelease-Return>")
        wait(root, win)
        assert not prompts and win.index == "1"
        assert not any(v.get() for v in win.mastectomy.values())
        assert sync.read(nas, record(1).case).result == sync.Result("first", masses=("RUO", "LC"))
        win.select("0")
        root.update()
        assert not win.mastectomy["L"].get()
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
    assert not work.masses and work.surgery == ("R", "L") and not work.mastectomy
    work.masses = ("LUI",)
    work.surgery = ("R",)
    sync.publish(tmp_path, base, work.result())
    new = sync.read(tmp_path, rec.case).result
    assert new.sites == ("RUO", "RLI") and new.masses == ("LUI",)
    assert new.operated_sides == ("R",)
    for bad in (sync.Result("first", surgery=("LC",)), sync.Result("first", masses=("R",)),
                sync.Result("first", mastectomy=("LR",)), sync.Result("first", mastectomy=("L", "L"))):
        with pytest.raises(ValueError):
            bad.validate(rec.case)
