"""Synthetic assistant / reporting PC exchange. No PACS or RIS connections."""
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_sync as s

CASE = s.Case.identify("0012345", "SYN-00019", "20260102")
GRADED = s.Prior("2024-02-29", "internal", "reported", "2")
EXTERNAL = s.Prior("2022-10-30", "external", "image_only")
PENDING = s.Prior("2021-10-30", "unknown", "reported")
FOUND = s.Result("found", (GRADED, EXTERNAL, PENDING))


def test_two_pcs(tmp_path, monkeypatch):
    folder = tmp_path / "模擬 NAS"
    folder.mkdir()
    for pc in ["assistant", "physician"]:
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / pc))
        assert s.configured_folder() is None
        s.configure(folder)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "assistant"))
    dest = s.configured_folder()
    start = s.read(dest, CASE)
    assert start.result is None
    saved = s.publish(dest, start, FOUND)
    assert s.publish(dest, saved, FOUND) == saved
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "physician"))
    source = s.configured_folder()
    assert len(s.index(source)) == 1
    assert s.read(source, CASE).result == FOUND
    for pid, acc in [("12345", "SYN-00019"), ("0012345", "SYN-000190")]:
        assert s.read(source, s.Case.identify(pid, acc, CASE.exam)).result is None
    with pytest.raises(ValueError):
        s.read(source, s.Case.identify("0012345", "SYN-00019", "20260103"))
    path, = folder.iterdir()
    assert all(v not in (path.name + path.read_text()) for v in ("0012345", "SYN-00019"))
    s.configure(None)
    assert s.configured_folder() is None and path.exists()


def test_stale_writer_and_identical_revision_race(tmp_path, monkeypatch):
    start = s.read(tmp_path, CASE)
    peer = s.publish(tmp_path, start, FOUND)
    with pytest.raises(s.Conflict):
        s.publish(tmp_path, start, s.Result("none"))
    # Force two clients to have read the same empty index before rename.
    with monkeypatch.context() as m:
        m.setattr(s, "read", lambda *args: start)
        with pytest.raises(s.Conflict):
            s.publish(tmp_path, start, s.Result("failed"))
    assert s.read(tmp_path, CASE) == peer
    assert list(tmp_path.glob("*.tmp")) == []
    assert s.publish(tmp_path, peer, s.Result("none")).revision == 2
    assert s.read(tmp_path, CASE).result.state == "none"
    assert len(list(tmp_path.glob("*.json"))) == 2


@pytest.mark.parametrize("bad", [
    s.Result("none", (EXTERNAL,)), s.Result("failed", (GRADED,)), s.Result("found"),
    s.Result("found", (GRADED, GRADED)), s.Result("unexpected"),
    s.Result("found", (s.Prior(CASE.exam, "internal", "reported"),)),
    s.Result("found", (s.Prior("2028-01-01", "external", "unknown"),)),
])
def test_invalid_result(tmp_path, bad):
    with pytest.raises(ValueError):
        s.publish(tmp_path, s.Snapshot(CASE), bad)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("changes", [
    {"grade": "8"}, {"report": "unknown"}, {"report": "image_only"},
    {"taken": "2023-02-29"}, {"source": "anything"}, {"report": "free text"},
])
def test_invalid_prior(changes):
    with pytest.raises(ValueError):
        s.Prior(**{**vars(GRADED), **changes})


@pytest.mark.parametrize("damage", ["truncated", "extra", "key", "oversize", "revision"])
def test_bad_latest_never_falls_back(tmp_path, damage):
    old = s.publish(tmp_path, s.Snapshot(CASE), FOUND)
    s.publish(tmp_path, old, s.Result("failed"))
    path, = tmp_path.glob("*-00000002.json")
    raw = path.read_text()
    path.write_text({"truncated": raw[:12], "extra": '{"name":"x",' + raw[1:],
                     "key": raw.replace(CASE.key, "a"*64), "oversize": " " * 50000,
                     "revision": raw.replace('"revision":2', '"revision":1')}[damage])
    with pytest.raises(ValueError):
        s.read(tmp_path, CASE)


def test_failure_and_temporary_files(tmp_path, monkeypatch):
    (tmp_path / ".ms-stale.tmp").write_bytes(b"partial")
    assert s.index(tmp_path) == {}
    with pytest.raises(OSError):
        s.read(tmp_path / "offline", CASE)
    def offline(fd):
        raise OSError()
    monkeypatch.setattr(s.os, "fsync", offline)
    with pytest.raises(OSError):
        s.publish(tmp_path, s.Snapshot(CASE), FOUND)
    assert s.index(tmp_path) == {}
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows tray")
def test_startup_and_standalone(tmp_path, monkeypatch):
    from app import main as server
    from bridge import prior_window
    from types import SimpleNamespace
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "machine"))
    s.configure(tmp_path)
    s.publish(tmp_path, s.Snapshot(CASE), FOUND)
    labels = []
    tray = server.RightPcController.__new__(server.RightPcController)
    tray._prior_action = SimpleNamespace(setText=labels.append)
    tray._ui_bridge = SimpleNamespace(priorStatus=SimpleNamespace(emit=labels.append))
    tray._refresh_priors()
    for _ in range(100):
        if len(labels) == 2:
            break
        time.sleep(.02)
    assert labels[-1] == "舊片同步…（索引 1 筆）"
    calls = []
    monkeypatch.setattr(prior_window, "main", lambda: calls.append(True))
    monkeypatch.setattr(server, "_acquire_single_instance", lambda: pytest.fail("bridge started"))
    assert server.main(["--prior-sync"]) == 0 and calls == [True]


@pytest.mark.skipif(sys.platform != "win32", reason="Tk on Windows")
def test_hidden_windows_round_trip(tmp_path, monkeypatch):
    from bridge import prior_window as ui
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *args, **kwargs: True)
    root = ui.tk.Tk()
    root.withdraw()
    def wait(window):
        deadline = time.monotonic() + 5
        while window.busy:
            assert time.monotonic() < deadline
            root.update()
            time.sleep(.005)
    try:
        for pc in ("assistant", "physician"):
            monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / pc))
            s.configure(tmp_path)
            window = ui.PriorWindow(root)
            wait(window)
            for var, value in zip(window.fields, ("0012345", "SYN-00019", "20260102")):
                var.set(value)
            window.load()
            wait(window)
            if pc == "assistant":
                window.taken.set("20240229")
                window.grade.set("BI-RADS 2")
                window.add()
                window.taken.set("20221030")
                assert window.grade.get() == "院外片"
                window.add()
                window.save()
                wait(window)
            assert window.rows == [s.Prior(GRADED.taken, "unknown", "reported", "2"), EXTERNAL], window.status.get()
            assert window.base.revision == 1
            window.clear()
            assert not window.rows and not window.tree.get_children() and not window.base
            for widget in root.winfo_children():
                widget.destroy()
    finally:
        root.destroy()
        # PriorWindow holds Tk variables in reference cycles. Collect them here, on
        # the Tk thread: if the collector runs later in another thread (e.g. the
        # bridge HTTP server in test_ris_inject), Variable.__del__ calls into Tcl
        # from that thread and can stall it.
        window = None
        import gc
        gc.collect()


@pytest.mark.skipif(sys.platform != "win32", reason="Tk on Windows")
def test_folder_change_closes_totals_window(tmp_path, monkeypatch):
    """The totals window reads only the folder it was opened with: changing or
    disabling the folder closes it, but not while it is still reading."""
    from bridge import prior_window as ui
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    old, new = tmp_path / "nas-old", tmp_path / "nas-new"
    old.mkdir()
    new.mkdir()
    s.configure(old)
    root = ui.tk.Tk()
    root.withdraw()
    def settle(window):
        deadline = time.monotonic() + 5
        while window.busy or (window.progress and window.progress.busy.active):
            assert time.monotonic() < deadline
            root.update()
            time.sleep(.005)
    try:
        window = ui.PriorWindow(root)
        settle(window)
        assert window.folder == old
        window.track()                                # totals read the old folder
        stats = window.progress
        settle(window)
        assert stats.folder == old

        monkeypatch.setattr(ui.filedialog, "askdirectory", lambda **kwargs: str(new))
        stats.busy.active = True                      # still reading: keep everything
        window.choose()
        assert window.folder == old and window.progress is stats and stats.win.winfo_exists()
        assert "進度與月統計" in window.status.get()
        stats.busy.active = False

        window.choose()                               # the old totals window goes
        settle(window)
        assert window.folder == new and s.configured_folder() == new
        assert window.progress is None and not stats.win.winfo_exists()

        window.track()                                # a new one reads the new folder
        stats = window.progress
        settle(window)
        assert stats.folder == new
        window.disable()                              # and 停用同步 closes it too
        assert window.progress is None and not stats.win.winfo_exists()
        assert window.folder is None and s.configured_folder() is None
    finally:
        root.destroy()
        window = stats = None                         # collect Tk variables on this thread
        import gc
        gc.collect()
