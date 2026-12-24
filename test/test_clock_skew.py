"""The two computers' clocks differ by almost ten minutes and cannot be set.

A new search must be taken all the same, by COM and by the clipboard, and an old one must not be.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta

import pytest
from test_search_link import Bench, new_request, other_sender

from workstation import search_receiver
from workstation.local_search import SearchOutcome
from workstation.search_packet import SearchRequest, encode_request

T0 = 639_330_624_000_000_000  # 2026-12-17 00:00 UTC
ALMOST_TEN_MINUTES = [-599.0, 599.0]


class TwoComputers(Bench):
    """A workstation and a right PC whose clock is `ahead` seconds ahead of it (negative: behind)."""

    def __init__(self, ahead: float) -> None:
        super().__init__()
        self.ahead = ahead
        self.start = self.now

    def left_ticks(self) -> int:
        return T0 + round((self.now - self.start) * 10_000_000)

    def right_ticks(self) -> int:
        return self.left_ticks() + round(self.ahead * 10_000_000)

    def pong(self) -> None:
        self.receiver.note_clock(self.right_ticks())

    def send(self, request: SearchRequest | None = None) -> str:
        """What the right PC sends now."""
        return encode_request(request or new_request(), self.right_ticks())

    def paste(self, text: str) -> bool:
        """`text` appears on the clipboard here. Is it searched for?"""
        before = len(self.ran)
        self.receiver.poll_clipboard()
        self.clip.put(text)
        self.now += 0.1
        self.receiver.poll_clipboard()
        self.work()
        return len(self.ran) > before

    def rejected(self) -> list[str]:
        return [e.message for e in self.events if e.kind == "rejected"]


@pytest.fixture
def computers(monkeypatch):
    def make(ahead: float) -> TwoComputers:
        bench = TwoComputers(ahead)
        monkeypatch.setattr(search_receiver, "utc_ticks", bench.left_ticks)
        return bench

    return make


# ---------------------------------------------------------------- new requests


@pytest.mark.parametrize("minutes", [-20, -15, -11, 11, 15, 20])
@pytest.mark.parametrize("route", ["com", "clipboard"])
def test_with_com_there_is_no_limit_to_the_difference(computers, minutes, route) -> None:
    b = computers(minutes * 60.0)
    b.pong()
    for held_up, taken in ((0.0, True), (50.0, True), (70.0, False)):
        text = b.send()
        b.now += held_up
        if route == "com":
            assert (b.receiver.submit(text) == "accepted") is taken
            b.work()
        else:
            assert b.paste(text) is taken
    assert all("逾時" in text for text in b.rejected()) and len(b.rejected()) == 1


@pytest.mark.parametrize("ahead", [*ALMOST_TEN_MINUTES, -603.0, 603.0, -5000.0, 5000.0])
@pytest.mark.parametrize("held_up, taken", [(0.0, True), (8.0, True), (59.0, True), (61.0, False), (599.0, False)])
def test_com_goes_by_the_right_pcs_own_clock(computers, ahead, held_up, taken) -> None:
    """The pong tells it, so neither the size nor the direction of the difference matters."""
    b = computers(ahead)
    b.pong()
    text = b.send()
    b.now += held_up
    assert b.receiver.submit(text) == ("accepted" if taken else "stale")
    assert ["逾時" in text for text in b.rejected()] == [True] * (not taken)


@pytest.mark.parametrize("ahead", ALMOST_TEN_MINUTES)
@pytest.mark.parametrize("took, clicks", [(80.0, True), (82.0, False)])
def test_the_time_to_open_counts_from_when_the_right_pc_sent_it(computers, ahead, took, clicks) -> None:
    b, seen = computers(ahead), []
    b.pong()
    text = b.send()
    b.now += 9

    def during(control) -> None:
        b.now += took  # 89 or 91 seconds since it was sent
        seen.append(control.begin_opening())
        b.outcome = SearchOutcome("opened" if seen[0] else "superseded", "x")

    b.during = during
    b.receiver.submit(text)
    b.work()
    assert seen == [clicks]


@pytest.mark.parametrize("ahead", [*ALMOST_TEN_MINUTES, -605.0, 605.0])
@pytest.mark.parametrize("route", ["com", "clipboard"])
def test_new_requests_are_taken_when_nobody_tells_the_difference(computers, ahead, route) -> None:
    """Clipboard only, or an older right PC whose pong has no clock."""
    b = computers(ahead)
    for _ in range(3):
        text = b.send()
        b.now += 8  # on its way
        if route == "com":
            assert b.receiver.submit(text) == "accepted"
            b.work()
        else:
            assert b.paste(text)
        b.now += 300
    assert b.rejected() == []


@pytest.mark.parametrize("ahead", ALMOST_TEN_MINUTES)
def test_clipboard_after_com_was_lost_still_knows_the_difference(computers, ahead) -> None:
    b = computers(ahead)
    b.pong()
    b.now += 3600
    late = b.send(new_request("1"))
    b.now += 61
    assert not b.paste(late)
    assert b.paste(b.send(new_request("2")))


# ---------------------------------------------------------------- old ones


@pytest.mark.parametrize("ahead", [*ALMOST_TEN_MINUTES, 0.0])
@pytest.mark.parametrize("held_up, taken", [(40.0, True), (70.0, False), (300.0, False), (1100.0, False)])
def test_clipboard_only_tells_a_delay_from_the_difference(computers, ahead, held_up, taken) -> None:
    """No pong ever: the messages before show by how much the clocks differ."""
    b = computers(ahead)
    assert b.paste(b.send())
    b.now += 120
    late = b.send()
    b.now += held_up
    assert b.paste(late) is taken
    assert b.paste(b.send())  # nor does it spoil anything for the next one
    if not taken:
        assert len(b.rejected()) == 1


@pytest.mark.parametrize("ahead", ALMOST_TEN_MINUTES)
def test_age_on_the_clipboard_and_on_the_way_add_up(computers, ahead) -> None:
    b = computers(ahead)
    assert b.paste(b.send())
    for on_the_way, waited, taken in ((20.0, 30.0, True), (40.0, 30.0, False)):
        text = b.send()
        b.now += on_the_way
        b.receiver.set_blocked(True)  # the report window is open
        assert not b.paste(text)
        b.now += waited
        b.receiver.set_blocked(False)
        b.receiver.poll_clipboard()
        assert len(b.jobs) == int(taken)
        b.work()


@pytest.mark.parametrize("ahead", ALMOST_TEN_MINUTES)
def test_an_hour_old_text_is_refused_without_knowing_anything(computers, ahead) -> None:
    b = computers(ahead)
    old = b.send()
    b.now += 3600
    assert not b.paste(old) and b.receiver.submit(old) == "invalid"
    assert len(b.rejected()) == 1 and "15 分鐘" in b.rejected()[0] and "重送目前檢單" in b.rejected()[0]
    assert b.paste(b.send())


@pytest.mark.parametrize("ahead", ALMOST_TEN_MINUTES)
def test_text_left_on_the_clipboard_and_repeats_are_not_searched_again(computers, ahead) -> None:
    b = computers(ahead)
    b.receiver.stop()
    left = b.send(new_request("1"))
    b.clip.put(left)
    b.receiver.start()  # it was there before anybody listened
    b.receiver.poll_clipboard()
    assert not b.jobs
    older, newer = new_request("2"), new_request("3")
    text = b.send(newer)
    assert b.paste(text)
    # Delivered once more, the one before it, and what was there at the start
    assert not b.paste(text) and not b.paste(b.send(older)) and not b.paste(left)
    assert [r.accession for r in b.ran] == ["3"]


def test_first_message_that_was_late_does_not_hide_later_delays(computers) -> None:
    """Nothing can tell that the very first one was held up. From the next one on the difference is known."""
    b = computers(599.0)
    first = b.send()
    b.now += 200
    assert b.paste(first)  # the known gap, see README
    assert b.paste(b.send())
    late = b.send()
    b.now += 70
    assert not b.paste(late)


# ---------------------------------------------------------------- clocks that do not stay


def test_clocks_that_drift_apart_for_weeks_do_not_make_new_requests_old(computers) -> None:
    b = computers(-599.0)
    assert b.paste(b.send())
    for _ in range(3):
        b.now += 30 * 86400
        b.ahead -= 90  # 35 ppm
        assert b.paste(b.send())
        late = b.send()
        b.now += 600
        assert not b.paste(late)


def test_clock_set_back_without_com_is_refused_until_receiving_is_switched_on_again(computers) -> None:
    """It looks exactly like a delay, so the user has to say so. The message tells how."""
    b = computers(599.0)
    assert b.paste(b.send())
    b.ahead = 0.0
    assert not b.paste(b.send()) and "重新勾選" in b.rejected()[-1]
    b.receiver.stop()
    b.receiver.start()
    assert b.paste(b.send())


def test_right_pc_restarted_with_its_clock_set_back_is_not_taken_for_the_older_one(computers) -> None:
    b = computers(599.0)
    b.pong()
    assert b.receiver.submit(b.send(other_sender(new_request("1"), "a" * 12))) == "accepted"
    b.work()
    b.ahead = 100.0
    b.pong()
    assert b.receiver.submit(b.send(other_sender(new_request("2"), "b" * 12))) == "accepted"
    b.work()
    assert b.receiver.submit(b.send(other_sender(new_request("3"), "a" * 12))) == "stale"


# ---------------------------------------------------------------- around midnight


def test_day_of_the_list_is_the_shared_folders_on_both_sides_of_midnight(tmp_path, monkeypatch) -> None:
    """The assistant's clock says 23:55 and the physician's 00:04; both have to mean the same list."""
    from bridge import handoff_store as store

    midnight = datetime(2026, 12, 18).timestamp()
    own = {}

    class Date(date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(own["day"])

    monkeypatch.setattr(store, "date", Date)
    for shared, day in ((midnight - 60, "2026-12-17"), (midnight + 60, "2026-12-18")):
        monkeypatch.setattr(store, "shared_now", lambda _folder, now=shared: now)
        for own["day"] in ("2026-12-17", "2026-12-18"):
            assert store.shared_day(store.read_clock(tmp_path)) == day
    clock = store.read_clock(tmp_path)
    monkeypatch.setattr(store.time, "monotonic", lambda real=time.monotonic: real() + 86400)
    assert store.shared_day(clock) == "2026-12-19"  # read yesterday
    own["day"] = "2026-12-20"
    assert store.shared_day(None) == "2026-12-20"  # no answer: this PC's own


def test_board_shows_the_list_imported_on_a_computer_with_another_day(tmp_path, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    from app import ui_handoff_board
    from bridge import handoff_store as store, prior_sync as sync

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    midnight = datetime(2026, 12, 18).timestamp()
    reads = []
    monkeypatch.setattr(store, "shared_now", lambda _folder: reads.append(1) or midnight - 60)
    case = sync.Case.identify("0012345", "MG-000001", "2026-12-17")
    store.publish_list(tmp_path, store.shared_day(store.read_clock(tmp_path)), [case])
    reads.clear()
    poller = ui_handoff_board.HandoffBoardPoller(folder_getter=lambda: tmp_path)
    for _ in range(2):
        assert poller.poll_once()
        deadline = time.monotonic() + 3
        while (poller._busy or poller.last_board is None) and time.monotonic() < deadline:
            time.sleep(0.01)
    assert poller.last_board.imported and poller.last_board.day == "2026-12-17"
    assert len(poller.last_board.cases) == 1 and len(reads) == 1  # the folder is not written to at every poll
    dialog = ui_handoff_board.HandoffBoardDialog(folder_getter=lambda: tmp_path, poller=poller)
    assert dialog.day_edit.text() == "2026-12-17"
    dialog.close()
    app.processEvents()


def test_the_exam_day_never_comes_from_a_clock(tmp_path, monkeypatch) -> None:
    """Today is only shown until RIS gives the exam day, and does not count as another day of the order."""
    from PySide6.QtWidgets import QApplication

    from app import config as rp_config, ui_main_window
    from app.stats_store import StatsStore

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui_main_window.sync, "configured_folder", lambda: None)
    exam = "2026-12-17"
    order = dict(pid="0012345", acc="MG-000001", exam=exam, image="")
    demo = dict(ok=True, patientId="0012345", accessionNo="MG-000001", orderAccession="MG-000001",
                screenAccession="MG-000001", examDate=exam, demographicsComplete=True, verifiedOrder=order)

    class Date(date):
        now = date(2026, 12, 17)

        @classmethod
        def today(cls):
            return cls.now

    monkeypatch.setattr(ui_main_window, "date", Date)
    win = ui_main_window.RightPcMainWindow(
        config_getter=lambda: dict(rp_config.DEFAULT_CONFIG), stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(demo))
    try:
        win.sync_from_ris()
        Date.now += timedelta(days=1)  # midnight, on this PC only
        win.sync_from_ris()
        assert win._exam_date_field.text() == exam and win._exam_anomaly == "" and win._prior_clash == ""
        demo.update(examDate="2026-12-18", verifiedOrder=dict(order, exam="2026-12-18"))
        win.sync_from_ris()  # RIS itself has two days for one order
        assert "資料異常" in win._exam_anomaly and win._exam_date_field.text() == exam
    finally:
        win.close()
        app.processEvents()
