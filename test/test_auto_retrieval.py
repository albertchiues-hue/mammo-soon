"""Tray control, calibration and life cycle of automatic image retrieval on the workstation."""

from __future__ import annotations

import gc
import json
import threading
import time

import pytest
from fake_securview import (
    ACC, BOUNDS, DAY, DIALOG_BUTTON, DIALOG_INPUT, LIST, LIST_BUTTON, NOTEPAD, PID, ROW_H, ROWS, VIEW_DAY, VIEW_PID,
    FakeSecurView, LineReader, calibration,
)
from PySide6.QtWidgets import QApplication, QMessageBox

from workstation import search_calibration, ui_search_calibrate
from workstation.auto_retrieval import AutoRetrieval
from workstation.config import DEFAULT_CONFIG, load_config, save_config
from workstation.local_search import SearchOutcome
from workstation.open_guard import OpenGuard
from workstation.search_calibration import Rect
from workstation.search_packet import SearchRequest, encode_request, utc_ticks
from workstation.search_receiver import SearchReceiver
from workstation.ui_search_calibrate import (
    CalibrationError, SearchCalibrationDialog, calibrate_dialog, calibrate_list, calibrate_viewer,
)

CELLS = [Rect(c.x, ROWS.y + ROW_H, c.w, c.h) for c in (PID, ACC, DAY)]


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class Link:
    def __init__(self) -> None:
        self.handle = None
        self.port = ""
        self.closed = False

    def start_listening(self, handle, port_setting="auto", cancel=None) -> None:
        self.handle, self.port, self.cancel = handle, port_setting, cancel

    def stop_listening(self) -> None:
        self.handle = None

    def close(self) -> None:
        self.closed, self.handle = True, None

    def answer(self, what, answerer) -> None:
        self.answers = {**getattr(self, "answers", {}), what: answerer}

    def knows(self, what) -> bool:
        return what in getattr(self, "replies", {})

    def ask(self, what, _timeout_s, **fields):
        """No right PC, or an older one. A test may give answers in `replies`."""
        self.asked = [*getattr(self, "asked", []), (what, fields)]
        return getattr(self, "replies", {}).get(what)


class Rig:
    def __init__(self, cal, folder, **config) -> None:
        self.config = {**DEFAULT_CONFIG, "auto_open_images": True, **config}
        self.guard = OpenGuard(lambda: folder / "guard" / "unverified.txt")
        self.link, self.desk = Link(), FakeSecurView()
        self.balloons: list[tuple[str, bool]] = []
        self.popup_open = self.settings_open = self.staged = False
        self.clip = ["", 1]
        self.auto = AutoRetrieval(
            config=lambda: self.config,
            save=self.config.update,
            link=self.link,
            busy=lambda: self.popup_open,
            unsent=lambda: self.staged,
            settings_open=lambda: self.settings_open,
            notify=lambda text, warning: self.balloons.append((text, warning)),
            make_desktop=lambda: self.desk,
            make_reader=lambda: LineReader("0012345", "0012346", "2026-12-17"),
            load=lambda: cal,
            receiver=lambda run, notify: SearchReceiver(
                run, notify, read_clipboard=lambda: self.clip[0], read_sequence=lambda: self.clip[1]
            ),
            guard=self.guard,
            spawn=lambda work: work(),
        )

    def settle(self, app) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.status in ("搜尋中…", "等待右機傳送"):
            app.processEvents()
            time.sleep(0.005)  # let the searching thread run

    @property
    def status(self) -> str:
        return self.auto.menu.actions()[0].text()


def packet(pid: str = "0012345") -> str:
    return encode_request(SearchRequest.create(pid, "123456789001", "2026-12-17"))


@pytest.fixture
def rig(qapp, tmp_path):
    made = []

    def make(cal=calibration(), **config) -> Rig:
        made.append(Rig(cal, tmp_path, **config))
        return made[-1]

    # A collection that starts on the searching thread would destroy Qt objects left over from
    # earlier tests there, and now and then deadlock with processEvents() on this one
    gc.collect()
    gc.disable()
    try:
        yield make
        for r in made:
            r.auto.shutdown()
            if r.auto._alert is not None:
                r.auto._alert.close()
    finally:
        gc.enable()


# ---------------------------------------------------------------- off by default


def test_off_by_default_and_only_true_turns_it_on(rig, tmp_path) -> None:
    assert load_config(tmp_path / "none.json")["auto_retrieval"] is False
    r = rig()
    r.auto.restore()
    assert not r.auto.receiver.enabled and r.link.handle is None and not r.auto._act_enable.isChecked()
    odd = rig(auto_retrieval="false")
    odd.auto.restore()
    assert not odd.auto.receiver.enabled


def test_images_are_only_opened_after_choosing_so(rig, qapp, tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"auto_retrieval": true, "auto_retrieval_open": true}', encoding="utf-8")  # saved by 1.4.22
    assert DEFAULT_CONFIG["auto_open_images"] is False and load_config(path)["auto_open_images"] is False
    for value in (load_config(path)["auto_open_images"], "false", 1):
        r = rig(auto_open_images=value)
        r.auto.set_enabled(True)
        r.link.handle(packet())
        r.settle(qapp)
        assert not r.desk.row_clicks and not r.auto._act_open.isChecked() and "相符" in r.status
    chosen = rig(auto_open_images=False)
    chosen.auto._act_open.trigger()
    assert chosen.config["auto_open_images"] is True
    chosen.auto.set_enabled(True)
    chosen.link.handle(packet())
    chosen.settle(qapp)
    assert len(chosen.desk.row_clicks) == 2


def test_enable_listens_on_com_and_saves_the_choice(rig) -> None:
    r = rig(serial_port="COM7")
    r.auto.set_enabled(True)
    assert r.config["auto_retrieval"] is True
    assert r.link.handle == r.auto.receiver.submit and r.link.port == "COM7"
    assert r.link.cancel == r.auto.receiver.cancel
    r.auto.set_enabled(False)
    assert r.config["auto_retrieval"] is False and r.link.handle is None and not r.auto.receiver.enabled


def test_clipboard_only_transport_does_not_open_the_com_port(rig) -> None:
    r = rig(transport="clipboard")
    r.auto.set_enabled(True)
    assert r.auto.receiver.enabled and r.link.handle is None
    r.config["transport"] = "serial_then_clipboard"
    r.auto.config_changed()
    assert r.link.handle is not None


def test_missing_calibration_or_other_screen_keeps_it_off(rig) -> None:
    from dataclasses import replace

    cal = calibration()
    for broken in (None, replace(cal, viewer_pid=None), replace(cal, desktop=Rect(0, 0, 10, 10))):
        r = rig(broken)
        r.auto.set_enabled(True)
        assert not r.auto.receiver.enabled and not r.auto._act_enable.isChecked()
        assert r.balloons and r.balloons[0][1]
    finds_only = rig(replace(cal, viewer_pid=None), auto_open_images=False)
    finds_only.auto.set_enabled(True)
    assert finds_only.auto.receiver.enabled


# ---------------------------------------------------------------- receiving


def test_com_request_opens_the_images(rig, qapp) -> None:
    r = rig()
    r.auto.set_enabled(True)
    assert r.link.handle(packet()) == "accepted"
    r.settle(qapp)
    assert len(r.desk.row_clicks) == 2 and "相符" in r.status and not r.balloons


def test_com_request_that_was_held_up_is_not_searched_for(rig, qapp) -> None:
    """Q03: the link has told the receiver the right PC's clock before the first search arrives."""
    r = rig()
    r.auto.set_enabled(True)
    r.link.on_right_clock(utc_ticks(), 0.01)
    late = encode_request(SearchRequest.create("0012345", "123456789001", "2026-12-17"), utc_ticks() - 61 * 10**7)
    assert r.link.handle(late) == "stale"
    r.settle(qapp)
    assert "逾時" in r.status and r.balloons[-1][1] and not r.desk.row_clicks
    assert r.link.handle(packet()) == "accepted"
    r.auto._set_status("搜尋中…")
    r.settle(qapp)
    assert len(r.desk.row_clicks) == 2


def test_search_that_gets_too_old_on_its_way_ends_before_the_first_click(rig, qapp) -> None:
    """Q03, with the real search: it was taken in time, but the screen took too long."""
    r = rig()
    r.auto.set_enabled(True)
    clock = r.auto.receiver._clock
    grab, grabs = r.desk.grab, []

    def slow_grab(*args):
        grabs.append(True)
        if len(grabs) == 3:
            r.auto.receiver._clock = lambda: clock() + 95
        return grab(*args)

    r.desk.grab = slow_grab
    assert r.link.handle(packet()) == "accepted"
    r.settle(qapp)
    assert len(grabs) >= 3 and not r.desk.row_clicks
    assert "逾時" in r.status and r.balloons[-1][1] and r.auto.receiver.enabled


def test_settings_or_calibration_window_answers_paused(rig) -> None:
    r = rig()
    r.auto.set_enabled(True)
    r.settings_open = True
    r.auto._tick()
    assert r.link.handle(packet()) == "paused"
    r.settings_open = False
    r.auto._tick()
    r.auto.open_calibration()
    assert r.link.handle(packet()) == "paused"  # at once, not only after the next tick
    r.auto._tick()
    assert r.link.handle(packet()) == "paused"
    r.auto._dialog.close()
    QApplication.sendPostedEvents(None, 0)
    QApplication.processEvents()


def test_report_window_answers_busy(rig) -> None:
    r = rig()
    r.auto.set_enabled(True)
    r.popup_open = True
    r.auto._tick()
    assert r.link.handle(packet()) == "busy"


def test_next_patient_is_not_opened_while_findings_are_staged(rig, qapp) -> None:
    """Patient A's findings are staged and the window closed with Esc; RIS moves on to patient B."""
    r = rig()
    r.auto.set_enabled(True)
    r.staged = True
    for _ in range(3):
        r.auto._tick()
    assert r.link.handle(packet()) == "busy"
    r.clip[:] = [packet(), 2]
    r.auto._tick()
    assert not r.auto.receiver.searching and not r.desk.keys and not r.desk.clicks
    assert "暫存病灶" in r.status and len(r.balloons) == 1 and "0012345" not in r.balloons[0][0]
    r.staged = False  # sent or cleared: the request still on the clipboard is taken now
    r.auto._tick()
    r.settle(qapp)
    assert len(r.desk.row_clicks) == 2


def test_wrong_images_stop_receiving_with_an_alert(rig, qapp) -> None:
    r = rig()
    r.desk.viewed = ("0012346", "2026-12-17")
    r.auto.set_enabled(True)
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.auto.receiver.enabled and r.link.handle is None and not r.auto._act_enable.isChecked()
    assert isinstance(r.auto._alert, QMessageBox) and "人工確認" in r.auto._alert.text()
    assert r.config["auto_retrieval"] is False
    r.auto.restore()  # the next start
    assert not r.auto.receiver.enabled
    r.auto.set_enabled(True)  # someone has looked and switches it on again
    assert r.auto.receiver.enabled and r.config["auto_retrieval"] is True


def test_unsafe_stop_survives_a_restart_when_the_settings_cannot_be_saved(rig, qapp, tmp_path) -> None:
    path = tmp_path / "config.json"
    save_config({**DEFAULT_CONFIG, "auto_retrieval": True, "auto_open_images": True}, path)
    r = rig(auto_retrieval=True)

    def disk_full(changes) -> bool:
        r.config.update(changes)
        return False  # what WorkstationApp._save_config_keys answers after an OSError

    r.auto._save = disk_full
    r.desk.viewed = ("0012346", "2026-12-17")
    r.auto.restore()
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.auto.receiver.enabled and r.guard.armed

    saved = load_config(path)
    assert saved["auto_retrieval"] is True and saved["auto_open_images"] is True  # the file still says on
    again = rig(**{key: saved[key] for key in ("auto_retrieval", "auto_open_images")})
    again.auto.restore()
    assert not again.auto.receiver.enabled and again.link.handle is None and not again.auto._act_enable.isChecked()
    assert again.balloons and again.balloons[0][1] and "SecurView" in again.balloons[0][0]
    again.auto.set_enabled(True)  # someone has looked
    assert again.auto.receiver.enabled and not again.guard.armed


def test_program_ended_during_a_search_is_not_started_again_by_itself(rig, qapp) -> None:
    r = rig(auto_retrieval=True)
    armed = []
    r.desk.after(0.9, lambda: armed.append(r.guard.armed))
    r.auto.restore()
    r.link.handle(packet())
    r.settle(qapp)
    assert armed == [True] and len(r.desk.row_clicks) == 2 and not r.guard.armed  # finished: nothing left behind
    r.guard.arm()  # as after a crash or a power cut
    again = rig(auto_retrieval=True)
    again.auto.restore()
    assert not again.auto.receiver.enabled and again.config["auto_retrieval"] is False


def test_nothing_is_searched_or_opened_when_the_safety_record_cannot_be_written(rig, qapp, tmp_path) -> None:
    r = rig()
    (tmp_path / "guard").write_text("a file where the folder should be")
    r.auto.set_enabled(True)
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.desk.keys and not r.desk.clicks and "安全紀錄" in r.status
    assert r.auto.receiver.enabled and r.balloons and r.balloons[0][1]


@pytest.mark.parametrize("key", ["auto_retrieval", "auto_open_images"])
def test_switching_off_stays_off_when_it_cannot_be_saved(rig, qapp, key) -> None:
    r = rig()
    r.auto.set_enabled(True)
    r.auto._save = lambda changes: r.config.update(changes) or False
    r.link.handle(packet())  # a search that ends safely afterwards must not lift it
    (r.auto.set_enabled if key == "auto_retrieval" else r.auto._set_open)(False)
    deadline = time.monotonic() + 10
    while r.auto.receiver.searching and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert r.guard.armed
    again = rig(auto_retrieval=True)
    again.auto.restore()
    assert not again.auto.receiver.enabled
    # The file still says "open"; receiving again must not bring that back by itself
    assert again.config["auto_open_images"] is False and not again.auto._act_open.isChecked()


def test_unticking_open_images_reaches_the_running_search(rig, qapp) -> None:
    r = rig()
    r.auto.set_enabled(True)
    r.desk.after(0.9, lambda: r.auto._set_open(False))  # typed and searched, not opened yet
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.desk.row_clicks and r.config["auto_open_images"] is False
    assert r.auto.receiver.enabled and "相符" in r.status  # goes on, only without opening
    r.link.handle(packet())
    r.auto._set_status("搜尋中…")
    r.settle(qapp)
    assert not r.desk.row_clicks


@pytest.mark.parametrize("seconds", [0.1, 0.9], ids=["typing", "reading the row"])
def test_ticking_open_images_again_does_not_give_it_back_to_the_running_search(rig, qapp, seconds) -> None:
    """M03: unticked and ticked again before the search asks the next time."""
    r = rig()
    r.auto.set_enabled(True)
    r.desk.after(seconds, lambda: (r.auto._set_open(False), r.auto._set_open(True)))
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.desk.row_clicks and r.config["auto_open_images"] is True and r.auto.receiver.enabled
    r.desk = r.auto._desktop = FakeSecurView()
    r.link.handle(packet())  # the next search may
    r.auto._set_status("搜尋中…")
    r.settle(qapp)
    assert len(r.desk.row_clicks) == 2


def test_ticking_open_images_during_a_search_counts_from_the_next_one(rig, qapp) -> None:
    r = rig(auto_open_images=False)
    r.auto.set_enabled(True)
    r.desk.after(0.9, lambda: r.auto._set_open(True))
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.desk.row_clicks and r.config["auto_open_images"] is True


def test_switching_off_and_on_while_the_images_are_checked_keeps_the_safety_record(rig, qapp) -> None:
    """M04: the program ends before that check is over; the settings say "on"."""
    r, seen = rig(), []
    r.auto.set_enabled(True)
    click, checking, go_on = r.desk.click, threading.Event(), threading.Event()

    def off_and_on() -> None:
        r.auto.set_enabled(False)
        r.auto.set_enabled(True)
        crashed = rig(**{key: r.config[key] for key in ("auto_retrieval", "auto_open_images")})
        seen.append((r.config["auto_retrieval"], r.guard.armed, crashed.guard.armed))
        crashed.auto.restore()
        seen.append((crashed.auto.receiver.enabled, crashed.config["auto_retrieval"], crashed.config["auto_open_images"]))

    def after_the_second_click() -> None:
        click()
        if len(r.desk.row_clicks) == 2:
            r.desk.after(0.2, lambda: (checking.set(), go_on.wait(5)))

    r.desk.click = after_the_second_click
    r.link.handle(packet())
    assert checking.wait(10)
    off_and_on()
    go_on.set()
    deadline = time.monotonic() + 10
    while r.auto.receiver.searching and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert seen == [(True, True, True), (False, False, False)]
    assert not r.guard.armed  # that check ended well after all


def test_record_of_an_unsafe_end_is_lifted_only_by_the_user(rig, qapp) -> None:
    r = rig()
    r.auto.set_enabled(True)
    r.auto._make_reader = lambda: 1 / 0  # the search itself crashes
    r.link.handle(packet())
    r.settle(qapp)
    assert r.guard.armed and not r.auto.receiver.enabled
    r.auto.set_enabled(True)
    assert not r.guard.armed


def test_leftover_record_is_looked_at_also_when_receiving_was_already_off(rig) -> None:
    r = rig(auto_retrieval=False, auto_open_images=True)
    r.guard.arm()
    r.auto.restore()
    assert r.config["auto_open_images"] is False and not r.auto._act_open.isChecked()
    assert not r.auto.receiver.enabled and len(r.balloons) == 1 and "SecurView" in r.balloons[0][0]
    again = rig(auto_retrieval=False, auto_open_images=False)  # and is not repeated at every start
    again.auto.restore()
    assert not again.balloons and "上次未完成核對" in again.status and again.guard.armed


def test_leaving_the_order_while_the_images_are_being_checked_is_too_late(rig, qapp) -> None:
    r, request, answers = rig(), SearchRequest.create("0012345", "123456789001", "2026-12-17"), []
    r.auto.set_enabled(True)
    click = r.desk.click

    def after_the_second_click() -> None:
        click()
        if len(r.desk.row_clicks) == 2:
            r.desk.after(0.2, lambda: answers.append(r.link.cancel(request.request_id)))

    r.desk.click = after_the_second_click
    r.link.handle(encode_request(request))
    r.settle(qapp)
    assert answers == ["opening"] and "影像病歷號與攝影日期相符" in r.status
    assert r.link.cancel(request.request_id) == "finished"


def test_every_search_frees_its_screen_grabber(rig, qapp) -> None:
    from types import SimpleNamespace

    from workstation.win_desktop import WindowsDesktop

    r = rig()
    r.auto.set_enabled(True)
    r.link.handle(packet())
    r.settle(qapp)
    assert r.desk.released == 1

    import threading

    closed = []
    desktop = object.__new__(WindowsDesktop)
    desktop._grabbers = threading.local()
    desktop.release()  # nothing grabbed on this thread yet
    desktop._grabbers.mss = SimpleNamespace(close=lambda: closed.append(True))
    desktop.release()
    desktop.release()
    assert closed == [True]


def test_report_window_opened_during_a_search_stops_it_before_the_double_click(rig, qapp) -> None:
    r = rig()
    r.auto.set_enabled(True)

    def open_window() -> None:
        r.popup_open = True
        r.auto.receiver.set_blocked(True)  # what the next tick does

    r.desk.after(0.9, open_window)
    r.link.handle(packet())
    r.settle(qapp)
    assert not r.desk.row_clicks


def test_harmless_failure_keeps_receiving_and_balloons_have_no_identifiers(rig, qapp) -> None:
    r = rig()
    r.desk.found = ("0012346", "123456789001", "2026-12-17")
    r.auto.set_enabled(True)
    r.link.handle(packet())
    r.settle(qapp)
    assert r.auto.receiver.enabled and len(r.balloons) == 1
    assert "001234" not in r.balloons[0][0] and "123456789" not in r.balloons[0][0]


def test_shutdown_during_a_search_returns_at_once(rig) -> None:
    import threading

    r = rig()
    hold = threading.Event()
    r.auto.receiver._run = lambda *_a: (hold.wait(5), SearchOutcome("failed", "x"))[1]
    r.auto.set_enabled(True)
    r.link.handle(packet())
    started = time.monotonic()
    r.auto.shutdown()
    assert time.monotonic() - started < 0.1 and r.link.closed
    hold.set()


# ---------------------------------------------------------------- the whole tray application


def test_application_shares_one_com_link_and_keeps_tray_settings(qapp, monkeypatch, tmp_path) -> None:
    from workstation import config as ws_config
    from workstation import main as ws_main

    path = tmp_path / "config.json"
    monkeypatch.setattr(ws_config, "get_config_path", lambda: path)
    monkeypatch.setattr("PySide6.QtWidgets.QApplication", lambda *_a: qapp)
    monkeypatch.setattr(ws_main, "set_dpi_aware", lambda: None)
    monkeypatch.setattr(ws_main.WorkstationApp, "_bind_listeners", lambda self: None)
    monkeypatch.setattr(ws_main.WorkstationApp, "_prewarm_ocr", lambda self: None)
    monkeypatch.setattr(ws_main, "get_cursor_pos", lambda: (0, 0))
    monkeypatch.setattr(qapp, "quit", lambda: None, raising=False)
    app = ws_main.WorkstationApp()
    try:
        assert not app.auto_retrieval.receiver.enabled
        app.popup._queue.append({"type": "arch", "side": "Rt"})
        assert not app.auto_retrieval._busy() and app.auto_retrieval._unsent()
        app.popup._clear_queue()
        assert not app.auto_retrieval._unsent()
        assert app.popup._serial_sender is app.com_link and app.auto_retrieval._link is app.com_link
        app._open_settings()
        assert app._calibrate_dlg._serial_sender is app.com_link
        stale = dict(app.config)
        app._save_config_keys({"auto_open_images": True})
        app._on_config_saved({**stale, "hotkey": "F4"})
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert app.config["auto_open_images"] is True and app.config["hotkey"] == "F4"
        assert saved["auto_open_images"] is True and saved["hotkey"] == "F4"

        def full_disk(_config) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(ws_main, "save_config", full_disk)
        assert app._save_config_keys({"auto_open_images": False}) is False
        assert app.config["auto_open_images"] is False  # in effect at once all the same
    finally:
        if app._calibrate_dlg is not None:
            app._calibrate_dlg.close()
        app._shutdown()
        app.popup.close()


# ---------------------------------------------------------------- calibration


def shown_list() -> FakeSecurView:
    desk = FakeSecurView()
    desk.list_shown, desk.front = True, LIST
    return desk


def test_calibration_round_trip_and_location(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert search_calibration.load_calibration() is None
    cal = calibration()
    path = search_calibration.save_calibration(cal)
    assert path.parent == tmp_path / "MammoSoon" and search_calibration.load_calibration() == cal
    path.write_text("{}", encoding="utf-8")
    assert search_calibration.load_calibration() is None


def test_trial_calibration_is_read_but_never_written(monkeypatch, tmp_path) -> None:
    import base64

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cal = calibration()

    def xml(rect: Rect) -> str:
        return (
            f"<Location><X>{rect.x}</X><Y>{rect.y}</Y></Location><Size><Width>{rect.w}</Width>"
            f"<Height>{rect.h}</Height></Size><X>{rect.x}</X><Y>{rect.y}</Y><Width>{rect.w}</Width>"
            f"<Height>{rect.h}</Height>"
        )

    def array(name: str, *rects: Rect) -> str:
        return f"<{name}>" + "".join(f"<Rectangle>{xml(r)}</Rectangle>" for r in rects) + f"</{name}>"

    red, green, blue = cal.highlight
    argb = (0xFF << 24 | red << 16 | green << 8 | blue) - (1 << 32)  # C# Color.ToArgb() is a signed int
    text = (
        '<?xml version="1.0"?><LayoutData>'
        f"<Desktop>{xml(cal.desktop)}</Desktop>"
        + array("List", cal.list_button, cal.list_rows, *cal.cells)
        + array("Dialog", cal.dialog_button, cal.dialog_input)
        + array("Viewer", cal.viewer_pid, cal.viewer_date)
        + f"<ListProcess>{cal.list_program}</ListProcess><DialogProcess>{cal.dialog_program}</DialogProcess>"
        f"<ViewerProcess>{cal.viewer_program}</ViewerProcess>"
        f"<LocalStamp>{base64.b64encode(cal.list_button_stamp).decode()}</LocalStamp>"
        f"<SearchStamp>{base64.b64encode(cal.dialog_button_stamp).decode()}</SearchStamp>"
        f"<Highlight>{argb}</Highlight></LayoutData>"
    )
    path = search_calibration.trial_calibration_path()
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    assert search_calibration.load_calibration() == cal
    search_calibration.save_calibration(cal)
    assert path.read_text(encoding="utf-8") == text


def test_list_step_rejects_unusable_boxes() -> None:
    desk = shown_list()
    image = desk.picture()
    good = [LIST_BUTTON, ROWS, *CELLS]
    assert calibrate_list(image, BOUNDS, "PatientList", good).highlight == (30, 90, 200)
    other_row = [Rect(c.x, ROWS.y, c.w, c.h) for c in (PID, ACC, DAY)]
    overlapping = [CELLS[0], CELLS[0], CELLS[2]]
    for boxes in (
        [LIST_BUTTON, ROWS, *other_row],
        [LIST_BUTTON, ROWS, *overlapping],
        [LIST_BUTTON, ROWS, CELLS[0], other_row[1], CELLS[2]],
        [Rect(800, 300, 60, 30), ROWS, *CELLS],
    ):
        with pytest.raises(CalibrationError):
            calibrate_list(image, BOUNDS, "PatientList", boxes)


def test_dialog_step_needs_an_empty_field_and_viewer_step_readable_text() -> None:
    desk = shown_list()
    cal = calibrate_list(desk.picture(), BOUNDS, "PatientList", [LIST_BUTTON, ROWS, *CELLS])
    desk.dialog_open, desk.typed = True, "12345"
    with pytest.raises(CalibrationError):
        calibrate_dialog(cal, desk.picture(), "PatientList", [DIALOG_BUTTON, DIALOG_INPUT])

    desk = FakeSecurView()
    desk.viewer_shows = ("0012345", "2026-12-17")
    reader = LineReader("0012345", "2026-12-17")
    done, pid, day = calibrate_viewer(cal, desk.picture(), "MammoViewer", [VIEW_PID, VIEW_DAY], reader)
    assert (pid, day, done.viewer_program) == ("0012345", "2026-12-17", "MammoViewer")
    with pytest.raises(CalibrationError):
        calibrate_viewer(cal, desk.picture(), "MammoViewer", [VIEW_PID, VIEW_DAY], LineReader())
    with pytest.raises(CalibrationError):  # the list is still on the screen
        calibrate_viewer(cal, shown_list().picture(), "MammoViewer", [VIEW_PID, VIEW_DAY], reader)


def test_calibration_window_runs_all_steps(qapp) -> None:
    desk, saved = shown_list(), []
    boxes = [[LIST_BUTTON, ROWS, *CELLS], [DIALOG_BUTTON, DIALOG_INPUT], [VIEW_PID, VIEW_DAY]]
    dialog = SearchCalibrationDialog(
        None, desk, lambda: LineReader("0012345", "2026-12-17"), save=saved.append,
        picker=lambda _image, _area, _labels, done: done(boxes[dialog._step]),
    )
    assert [b.isEnabled() for b in dialog._buttons] == [True, False, False]
    dialog._step = 0
    dialog._grab()
    desk.dialog_open = True
    dialog._step = 1
    dialog._grab()
    desk.dialog_open = desk.list_shown = False
    desk.front, desk.viewer_shows = 3, ("0012345", "2026-12-17")
    dialog._step = 2
    dialog._grab()
    assert len(saved) == 3 and saved[-1].can_open and "0012345" in dialog.message.text()
    desk.front = NOTEPAD
    dialog._grab()
    assert "SecurView" in dialog.message.text() and len(saved) == 3
    dialog.close()


def test_pane_maps_scaled_monitors_to_desktop_pixels(qapp) -> None:
    import numpy as np
    from PySide6.QtCore import QRect

    pane = ui_search_calibrate._Pane(None, QRect(0, 0, 960, 540), Rect(1200, 100, 1920, 1080),
                                     np.zeros((1080, 1920, 3), np.uint8))
    assert pane.to_desktop(QRect(10, 20, 30, 40)) == Rect(1220, 140, 60, 80)
    pane.close()
