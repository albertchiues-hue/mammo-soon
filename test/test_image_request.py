"""Right PC: order classification, change detection, and COM-first delivery to the workstation."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import app.config as rp_config
import pytest
from app.image_request import Delivery, ImageRequester, ImageRequestService, no_com
from app.ris_orders import OrderWatcher, confirm_row, is_mammography_order, nothing_open
from bridge import mammo_ris_inject
from test_search_link import FakePort

from workstation import clipboard_win
from workstation.search_packet import (
    LATEST_OPEN_S, MAX_CLOCK_SKEW_S, OPEN_TTL_S, REQUEST_TTL_S, SearchRequest, could_be_new, decode_request,
    encode_request, request_id_of,
)
from workstation.serial_link import SearchSendResult, SerialReceiverManager

# ---------------------------------------------------------------- classification


@pytest.mark.parametrize(
    "name",
    [
        "高風險族群篩檢(40-74歲)(乳癌防治活動3D+s2D)", "乳癌篩檢", "外展巡迴車", "乳房斷層攝影", "自費乳房攝影",
        "Mammography", "巡迴乳攝", "ＭＡＭＭＯＧＲＡＰＨＹ", "乳房超音波、乳房攝影", "乳房攝影(含超音波)",
        "Digital Breast Tomosynthesis", "乳房X光攝影", "胸部X光、乳攝",
    ],
)
def test_mammography_names(name: str) -> None:
    assert is_mammography_order(name)


@pytest.mark.parametrize(
    "name",
    [
        "", "乳房超音波", "Breast sonography", "乳房超音波(乳癌篩檢追蹤)", "高風險肺癌篩檢 低劑量CT", "巡迴車胸部X光",
        "乳房磁振造影", "MR Mammography", "乳房攝影導引切片", "Mammography guided biopsy", "Mammo needle localization",
        "乳房標本攝影 mammo specimen", "乳管攝影", "胸部X光", "Chest PA", "腹部電腦斷層", "骨密度", "大腸癌篩檢",
        "MAMMO-guided FNA",
    ],
)
def test_other_names(name: str) -> None:
    assert not is_mammography_order(name)


def test_exam_code_helps_only_when_the_name_does_not_say_otherwise() -> None:
    assert is_mammography_order("", "HMAMM041A21001") and is_mammography_order("新篩檢項目", "HMAMM041A21001")
    assert not is_mammography_order("乳房攝影導引切片", "HMAMM041A21001")
    assert not is_mammography_order("", "XR001")


@pytest.mark.parametrize("name", ["乳房磁振造影", "MR Mammography", "乳房超音波", "胸部X光", "乳房標本攝影", "超音波、乳房磁振"])
def test_exam_code_never_overrules_a_name_that_says_another_examination(name) -> None:
    assert not is_mammography_order(name, "HMAMM041A21001")


@pytest.mark.parametrize("code", ["HMAMM999", "MAMMO-MRI", "XMAMMX", "HMAMM041A210011"])
def test_only_confirmed_exam_codes_count(code) -> None:
    assert not is_mammography_order("", code) and not is_mammography_order("新項目", code)


# ---------------------------------------------------------------- one reading


def row(accession: str = "123456789", patient: str = "0012345", name: str = "乳房攝影", code: str = "M1", **changes):
    return {
        "ok": True, "rowFound": True, "rowMatchesVisible": True, "patientId": patient, "visiblePatientId": patient,
        "accessionNo": accession + "001", "visibleAccessionNo": accession, "examDate": "2026.12.17 10:00",
        "orderName": name, "examCode": code, **changes,
    }


def test_row_gives_the_image_accession() -> None:
    order = confirm_row(row())
    assert (order.patient_id, order.accession, order.study_date) == ("0012345", "123456789001", "2026-12-17")


@pytest.mark.parametrize(
    "changes",
    [
        {"ok": False}, {"rowFound": False}, {"rowMatchesVisible": False}, {"rowMatchesVisible": "true"},
        {"visiblePatientId": "0099999"}, {"visiblePatientId": "12345"}, {"visiblePatientId": ""},
        {"visibleAccessionNo": "987654321"}, {"visibleAccessionNo": ""}, {"accessionNo": None},
        {"patientId": "00 12"}, {"examDate": ""}, {"examDate": "2026.02.31"},
    ],
)
def test_half_loaded_or_inconsistent_rows_are_not_orders(changes) -> None:
    assert confirm_row(row(**changes)) is None


# ---------------------------------------------------------------- change detection


class Screen:
    """Feeds an OrderWatcher every 0.1 s and collects what it wants opened."""

    def __init__(self, first=None, known: bool = True) -> None:
        self.watcher, self.now, self.sent = OrderWatcher(), 0.0, []
        self.show(first, 0.5, known)

    def show(self, reading, seconds: float = 2.0, known: bool = True) -> list[str]:
        order = confirm_row(reading, "s1") if reading else None
        before = len(self.sent)
        for _ in range(round(seconds / 0.1)):
            self.now += 0.1
            ready = self.watcher.observe(order, self.now, known=known)
            if ready is not None:
                self.sent.append(ready.accession)
        return self.sent[before:]


def test_each_opened_mammography_order_is_sent_once() -> None:
    screen = Screen()
    assert screen.show(row("1")) == ["1001"]
    assert screen.show(row("1"), 60) == []
    assert screen.show(row("2")) == ["2001"]
    assert screen.show(row("1")) == ["1001"]


def test_order_already_open_at_the_start_is_not_sent_until_asked() -> None:
    screen = Screen(row("1"))
    assert screen.sent == [] and screen.show(row("1")) == []
    screen.watcher.send_again()
    assert screen.show(row("1")) == ["1001"]
    assert screen.show(row("2")) == ["2001"] and screen.show(row("1")) == ["1001"]


def test_order_open_behind_an_unusable_first_reading_counts_as_open_at_the_start() -> None:
    screen = Screen(None, known=False)  # RIS not answering yet, or half loaded
    assert screen.show(row("1")) == []
    assert screen.show(row("2")) == ["2001"]


def test_slow_answers_do_not_shorten_the_confirmation() -> None:
    watcher = OrderWatcher()
    watcher.observe(None, 0.0)
    order = confirm_row(row("1"), "s1")
    assert watcher.observe(order, 1.0, 3.0) is None
    assert watcher.observe(order, 3.1, 5.0) is None  # asked only 0.1 s after the first answer
    assert watcher.observe(order, 5.1, 5.2) is order


@pytest.mark.parametrize(
    "reading, certain",
    [
        ({"ok": True, "rowFound": False}, True),
        ({"ok": True, "rowFound": False, "visiblePatientId": " ", "visibleAccessionNo": None}, True),
        ({"ok": False, "rowFound": False}, False), ({"ok": True}, False),
        ({"ok": True, "rowFound": False, "reflectError": "x"}, False),
        ({"ok": True, "rowFound": False, "visibleAccessionNo": "123456789"}, False),
        (row(rowMatchesVisible=False), False),
    ],
)
def test_when_it_is_certain_that_no_order_is_open(reading, certain) -> None:
    assert nothing_open(reading) is certain


def test_non_mammography_never_triggers_and_returning_does_not_resend() -> None:
    screen = Screen()
    assert screen.show(row("5", name="乳房超音波", code="U1")) == []
    assert screen.show(row("1")) == ["1001"]
    assert screen.show(row("5", name="乳房超音波", code="U1")) == []
    assert screen.show(row("1")) == []  # the workstation still shows it


def test_undelivered_order_is_sent_when_opened_again_but_not_in_a_loop() -> None:
    screen = Screen()
    screen.show(row("1"))
    screen.watcher.not_delivered()
    assert screen.show(row("1"), 30) == []
    screen.show(row("5", name="乳房超音波", code="U1"))
    assert screen.show(row("1")) == ["1001"]


def test_one_reading_is_not_enough() -> None:
    screen = Screen()
    for accession in "123456":
        assert screen.show(row(accession), 0.2) == []
    assert screen.show(row("6"), 0.2) == ["6001"]


def test_inconsistent_reading_restarts_the_confirmation() -> None:
    screen = Screen()
    assert screen.show(row("1"), 0.2) == []
    assert screen.show(row("1", rowMatchesVisible=False), 0.1) == []
    assert screen.show(row("1"), 0.2) == []
    assert screen.show(row("1"), 0.2) == ["1001"]


def test_order_name_left_over_from_the_previous_order_is_not_trusted() -> None:
    screen = Screen()
    screen.show(row("1", name="乳房攝影", code="M1"))
    # The row is already the ultrasound order; the order table still says mammography
    assert screen.show(row("2", name="乳房攝影", code="U1"), 0.8) == []
    assert screen.show(row("2", name="乳房超音波", code="U1")) == []


def test_order_name_filled_in_late_is_recognised() -> None:
    screen = Screen()
    screen.show(row("5", name="乳房超音波", code="U1"))
    assert screen.show(row("1", name="", code="X")) == []
    assert screen.show(row("1", name="乳房攝影", code="X")) == ["1001"]


def test_same_kind_of_order_is_confirmed_quickly() -> None:
    screen = Screen()
    screen.show(row("1"))
    assert screen.show(row("2"), 0.5) == ["2001"]


# ---------------------------------------------------------------- delivery


class Clip:
    def __init__(self) -> None:
        self.text, self.seq, self.error = "", 10, None
        self.writes: list[str] = []

    def copy(self, text: str) -> None:
        self.text, self.seq = text, self.seq + 1

    def sequence(self) -> int:
        return self.seq

    def replace(self, text: str, expected_seq: int, cancelled=lambda: False) -> int:
        if self.error:
            raise self.error
        if self.seq != expected_seq:
            raise clipboard_win.ClipboardChanged("changed")
        self.copy(text)
        self.writes.append(text)
        return self.seq

    def clear_if(self, text: str, expected_seq: int) -> int:
        if (self.text, self.seq) != (text, expected_seq):
            return 0
        self.copy("")
        return self.seq


class Post:
    def __init__(self, *statuses: str, consumed=lambda seq: True) -> None:
        self.statuses, self.packets, self.clip = list(statuses), [], Clip()
        self.cancelled, self.cancel_answer = [], "no_listener"
        self.by_clipboard: list[bool] = []  # what the cancels said about it
        self.requester = ImageRequester(self._com, consumed, self.clip, cancel_com=self._cancel)

    def _cancel(self, request_id: str, by_clipboard: bool) -> str:
        self.cancelled.append(request_id)
        self.by_clipboard.append(by_clipboard)
        return self.cancel_answer

    def _com(self, packet: str) -> SearchSendResult:
        self.packets.append(packet)
        return SearchSendResult(self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0], "COM5")


@pytest.mark.parametrize("status", ["accepted", "duplicate"])
def test_com_success_leaves_the_clipboard_alone(status) -> None:
    post = Post(status)
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "com"
    assert post.clip.writes == [] and not post.requester.pending and post.requester.step(1.0) is None
    sent = decode_request(post.packets[0])
    assert (sent.patient_id, sent.accession, sent.study_date) == ("0012345", "123456789001", "2026-12-17")


@pytest.mark.parametrize(
    "status", ["no_listener", "write_failed", "ack_timeout", "busy", "error"]
)
def test_anything_else_falls_back_to_the_clipboard_with_the_same_id(status) -> None:
    post = Post(status)
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "clipboard"
    assert [request_id_of(t) for t in post.clip.writes] == [request_id_of(post.packets[0])]
    assert not post.requester.pending


def test_unread_foreign_clipboard_is_not_overwritten_and_retries_keep_the_id() -> None:
    seen: set[int] = set()
    post = Post("no_listener", consumed=lambda seq: seq in seen)
    post.clip.copy("MAMMO_HELPER_V1:{...}")
    post.requester.request(confirm_row(row()))
    for step in range(4):
        assert post.requester.step(step * 0.5).status == "waiting"
    assert post.clip.text.startswith("MAMMO_HELPER_V1")
    seen.add(post.clip.seq)
    assert post.requester.step(3.0).status == "clipboard"
    assert len({request_id_of(p) for p in post.packets + post.clip.writes}) == 1
    # Every attempt carries a fresh time
    assert len(set(post.packets)) == len(post.packets) == 5


def test_com_is_tried_again_while_the_clipboard_is_not_free() -> None:
    post = Post("no_listener", "no_listener", "accepted", consumed=lambda seq: False)
    post.requester.request(confirm_row(row()))
    results = [post.requester.step(t).status for t in (0.0, 0.5, 1.0)]
    assert results == ["waiting", "waiting", "com"] and not post.clip.writes


def test_unwatched_clipboard_must_be_quiet_for_two_seconds() -> None:
    post = Post("no_listener", consumed=lambda seq: None)
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting"
    post.clip.copy("something new")
    assert post.requester.step(1.9).status == "waiting"
    assert post.requester.step(3.0).status == "waiting"
    assert post.requester.step(4.0).status == "clipboard"


@pytest.mark.parametrize("error", [OSError("busy"), clipboard_win.ClipboardChanged("changed")])
def test_clipboard_errors_are_retried_then_given_up(error) -> None:
    post = Post("no_listener")
    post.clip.error = error
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting"
    assert post.requester.step(15.0).status == "failed" and not post.requester.pending


def test_own_text_is_cleared_after_30_seconds_but_nobody_elses() -> None:
    post = Post("no_listener")
    post.requester.request(confirm_row(row()))
    post.requester.step(0.0)
    post.requester.step(29.0)
    assert post.clip.text
    post.requester.step(30.0)
    assert post.clip.text == ""

    post.requester.request(confirm_row(row("2")))
    post.requester.step(40.0)
    post.clip.copy("copied by the user")
    post.requester.step(80.0)
    assert post.clip.text == "copied by the user"


class FakeUser32:
    """The Win32 clipboard; `on_close` is what other programs do as soon as it is free."""

    def __init__(self) -> None:
        self.text, self.seq, self.is_open, self.refuse, self.on_close = "", 10, False, False, []

    def OpenClipboard(self, _owner) -> bool:
        if self.refuse or self.is_open:
            return False
        self.is_open = True
        return True

    def CloseClipboard(self) -> bool:
        self.is_open = False
        if self.on_close:
            self.on_close.pop(0)()
        return True

    def EmptyClipboard(self) -> bool:
        self.text, self.seq = "", self.seq + 1
        return self.is_open

    def SetClipboardData(self, _format: int, text: str) -> bool:
        self.text, self.seq = text, self.seq + 1
        return self.is_open

    def GetClipboardSequenceNumber(self) -> int:
        return self.seq

    def copy(self, text: str) -> None:
        self.text, self.seq = text, self.seq + 1


@pytest.fixture
def user32(monkeypatch) -> FakeUser32:
    fake = FakeUser32()
    monkeypatch.setattr(clipboard_win, "user32", fake)
    monkeypatch.setattr(clipboard_win, "_global_text", lambda text: text)
    monkeypatch.setattr(clipboard_win, "_open_text", lambda: fake.text if fake.is_open else 1 / 0)
    monkeypatch.setattr(clipboard_win.time, "sleep", lambda _s: None)
    monkeypatch.setattr(clipboard_win.ctypes, "get_last_error", lambda: 5, raising=False)
    return fake


def test_written_text_is_known_by_its_own_sequence_number(user32) -> None:
    assert clipboard_win.replace_clipboard_text("ours", 10) == user32.seq == 12
    user32.on_close = [lambda: setattr(user32, "seq", 15)]  # Windows itself counts on
    assert clipboard_win.replace_clipboard_text("next", 12) == 15 and not user32.is_open
    with pytest.raises(clipboard_win.ClipboardChanged):
        clipboard_win.replace_clipboard_text("late", 12)


def test_text_copied_right_after_ours_is_not_taken_for_ours(user32) -> None:
    user32.on_close = [lambda: user32.copy("MAMMO_HELPER_V1:{...}")]
    with pytest.raises(clipboard_win.ClipboardChanged):
        clipboard_win.replace_clipboard_text("ours", 10)
    assert user32.text == "MAMMO_HELPER_V1:{...}" and not user32.is_open
    waited = []
    with pytest.raises(clipboard_win.ClipboardCancelled):  # switched off while waiting for the clipboard
        clipboard_win.replace_clipboard_text("ours", user32.seq, lambda: waited.append(user32.is_open) or True)
    assert waited == [True] and user32.text == "MAMMO_HELPER_V1:{...}" and not user32.is_open

    # The other program is still holding it: only the number from our own write is safe
    user32.on_close = [lambda: (user32.copy("a report"), setattr(user32, "refuse", True))]
    ours = clipboard_win.replace_clipboard_text("ours", user32.seq)
    assert ours != user32.seq and user32.text == "a report"


def test_text_that_cannot_be_read_back_has_been_on_the_clipboard_all_the_same(user32, monkeypatch) -> None:
    def broken() -> str:
        raise OSError("lost")

    monkeypatch.setattr(clipboard_win, "_open_text", broken)
    with pytest.raises(clipboard_win.ClipboardOverwritten):
        clipboard_win.replace_clipboard_text("ours", 10)
    assert user32.text == "ours" and not user32.is_open


def test_report_copied_right_after_our_request_is_not_overwritten(user32) -> None:
    from app.image_request import WindowsClipboard

    requester = ImageRequester(
        lambda _packet: SearchSendResult("no_listener"), lambda seq: seq == 10, WindowsClipboard()
    )
    user32.on_close = [lambda: user32.copy("MAMMO_HELPER_V1:{...}")]
    requester.request(confirm_row(row("1")))
    assert requester.step(0.0).status == "waiting"
    requester.request(confirm_row(row("2")))
    assert requester.step(1.0).status == "waiting" and user32.text == "MAMMO_HELPER_V1:{...}"


def test_next_order_may_replace_our_own_unread_text_and_gets_a_new_id() -> None:
    post = Post("no_listener", consumed=lambda seq: seq == 10)
    post.requester.request(confirm_row(row("1")))
    assert post.requester.step(0.0).sent
    post.requester.request(confirm_row(row("2")))
    assert post.requester.step(1.0).sent
    first, second = post.clip.writes
    assert request_id_of(first) != request_id_of(second) and decode_request(second).accession == "2001"


def test_com_success_takes_back_our_older_text() -> None:
    post = Post("no_listener", "accepted")
    post.requester.request(confirm_row(row("1")))
    assert post.requester.step(0.0).status == "clipboard" and post.clip.text
    post.requester.request(confirm_row(row("2")))
    assert post.requester.step(1.0).status == "com" and post.clip.text == ""


def test_stale_answer_is_retried_with_a_later_stamp_and_not_by_clipboard() -> None:
    post = Post("stale", "accepted")
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting" and not post.clip.writes
    assert post.requester.step(1.0).status == "com"
    first, second = map(decode_request, post.packets)
    assert first.request_id == second.request_id and first.ticks < second.ticks


def test_request_waits_while_ris_does_not_show_its_order_and_is_then_given_up() -> None:
    post = Post("accepted")
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0, on_screen=False) is None and post.requester.pending
    assert post.requester.step(14.9, on_screen=False) is None
    assert post.requester.step(15.0, on_screen=False).status == "failed"
    assert not post.requester.pending and not post.packets and not post.clip.writes


def test_nothing_goes_to_the_clipboard_when_switched_off_during_the_com_attempt() -> None:
    post, off = Post("ack_timeout"), []
    send = post.requester._send_com
    post.requester._send_com = lambda packet: off.append(True) or send(packet)
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0, stopped=lambda: bool(off)) is None
    assert len(post.packets) == 1 and not post.clip.writes
    assert post.requester.step(1.0, stopped=lambda: bool(off)) is None and len(post.packets) == 1


@pytest.mark.parametrize(
    "answer, undelivered",
    [("cancelled", True), ("not_received", True), ("unknown", False), ("finished", False), ("no_listener", False)],
)
def test_cancel_calls_off_the_last_search_once(answer, undelivered) -> None:
    post = Post("accepted")
    post.cancel_answer = answer
    post.requester.request(confirm_row(row()))
    post.requester.step(0.0)
    assert post.requester.cancel() is undelivered
    assert post.cancelled == [request_id_of(post.packets[0])]
    assert post.requester.cancel() is False and len(post.cancelled) == 1


def test_nothing_goes_to_the_clipboard_when_switched_off_while_waiting_for_it() -> None:
    post, off = Post("no_listener"), []

    def replace(text, seq, cancelled) -> int:
        off.append(True)  # switched off while another program holds the clipboard
        if cancelled():
            raise clipboard_win.ClipboardCancelled("off")
        return Clip.replace(post.clip, text, seq)

    post.clip.replace = replace
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0, stopped=lambda: bool(off)) is None
    assert off and not post.clip.writes and not post.requester.holds_clipboard


def test_nothing_is_sent_after_the_time_to_give_up_even_if_ris_shows_the_order_again() -> None:
    post = Post("accepted")
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0, on_screen=False) is None
    assert post.requester.step(15.0, on_screen=True).status == "failed" and not post.packets


def test_request_with_a_lost_reply_is_called_off_while_the_clipboard_is_busy() -> None:
    """The workstation accepted it; only its answer did not get through."""
    for answer, undelivered, warned in (
        ("cancelled", True, False), ("not_received", True, False), ("finished", False, False),
        ("opening", False, True), ("no_listener", False, True), ("unknown", False, True), ("disabled", False, True),
    ):
        post = Post("ack_timeout", consumed=lambda seq: False)
        post.cancel_answer = answer
        post.requester.request(confirm_row(row()))
        assert post.requester.step(0.0).status == "waiting"
        assert post.requester.cancel(1.0) is undelivered
        assert post.cancelled == [request_id_of(post.packets[0])]
        assert bool(post.requester.cancel_warning) is warned


def test_every_request_the_workstation_may_still_have_is_called_off() -> None:
    post = Post("ack_timeout", "no_listener", "accepted", consumed=lambda seq: False)
    ids = []
    for accession in "12":
        post.requester.request(confirm_row(row(accession)))
        post.requester.step(0.0)
        ids.append(request_id_of(post.packets[-1]))
    assert post.cancelled == ids[:1]  # M01: as soon as RIS shows the second one
    assert post.requester.cancel_warning
    assert post.requester.cancel(1.0) is True  # the second never left this computer
    assert post.cancelled == ids[:1] and not post.requester.cancel_warning
    post.requester.request(confirm_row(row("3")))
    assert post.requester.step(2.0).status == "com"
    post.requester.cancel(3.0)
    assert post.cancelled == [ids[0], request_id_of(post.packets[-1])]


def test_sending_the_same_order_again_does_not_call_it_off_but_leaving_calls_off_both() -> None:
    post = Post("accepted")
    post.cancel_answer = "cancelled"
    for now in (0.0, 1.0):
        post.requester.request(confirm_row(row(), f"session {now}"), now)
        post.requester.step(now)
    assert not post.cancelled
    assert post.requester.cancel(2.0) is True
    assert sorted(post.cancelled) == sorted(map(request_id_of, post.packets)) and len(post.cancelled) == 2


def test_request_that_the_workstation_gave_up_is_sent_under_a_new_id_not_shown_as_accepted() -> None:
    """M06: accepted with a lost reply, then dropped because the report window was opened."""
    post = Post("ack_timeout", "cancelled", "busy", consumed=lambda seq: False)
    post.requester.request(confirm_row(row()))
    results = [post.requester.step(t) for t in (0.0, 1.0, 2.0)]
    assert [r.status for r in results] == ["waiting"] * 3 and "重新傳送" in results[1].reason
    first, second, third = map(request_id_of, post.packets)
    assert first == second != third and not post.clip.writes
    failed = post.requester.step(15.0)
    assert failed.status == "failed" and not failed.uncertain  # every answer said that nothing was taken


def test_uncertain_port_is_remembered_whatever_the_other_port_answers() -> None:
    """M02: port 1 may have taken it, port 2 says busy."""
    post = Post("busy", consumed=lambda seq: False)
    post.requester._send_com = lambda packet: post.packets.append(packet) or SearchSendResult("busy", "COM2", True)
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting"
    assert post.requester.cancel(1.0) is False
    assert post.cancelled == [request_id_of(post.packets[0])] and post.requester.cancel_warning


@pytest.mark.parametrize("status", ["accepted", "no_listener"])
def test_unconfirmed_cancel_is_a_reason_to_warn_as_long_as_a_workstation_could_take_the_request(status) -> None:
    """P05: a workstation takes messages much older than a minute when the clocks differ. Q03: and it may
    need until its last moment to open the images."""
    for now, warned in ((61.0, True), (1200.0, True), (LATEST_OPEN_S, True), (LATEST_OPEN_S + 1, False)):
        post = Post(status)
        post.requester.request(confirm_row(row()))
        assert post.requester.step(0.0).sent
        post.requester.cancel(now)
        assert len(post.cancelled) == 1 and bool(post.requester.cancel_warning) is warned


def test_a_message_can_be_taken_no_later_than_the_right_pc_answers_for_it() -> None:
    """P05: the workstation's clock is as far behind as allowed, the message as old as allowed. Q03: taken
    at that moment it may still be opened until OPEN_TTL_S later."""
    oldest_s = 2 * MAX_CLOCK_SKEW_S + REQUEST_TTL_S
    assert oldest_s + OPEN_TTL_S < LATEST_OPEN_S
    assert could_be_new(oldest_s - MAX_CLOCK_SKEW_S) and not could_be_new(oldest_s - MAX_CLOCK_SKEW_S + 0.01)


def test_text_nobody_can_take_back_still_warns_when_ris_leaves_a_minute_later() -> None:
    s = Station("no_listener")
    s.run()

    def busy(_text, _seq) -> int:
        raise OSError("busy")

    s.post.clip.clear_if = busy
    s.row = row("1")
    s.run(65.0)
    assert s.post.clip.text and not any(problem for _, problem in s.said)
    s.row = NOTHING
    s.run()
    assert s.post.requester.holds_clipboard and "未確認取消" in s.said[-1][0] and s.said[-1][1]


def test_cancel_says_whether_the_request_has_been_on_the_clipboard() -> None:
    """P01: also when it was there only for a moment, and whatever a port answers afterwards."""
    for status, by_clipboard in (("accepted", False), ("busy", True)):
        post = Post(status)
        post.requester.request(confirm_row(row()))
        post.requester.step(0.0)
        post.requester.cancel(1.0)
        assert post.by_clipboard == [by_clipboard]

    post = Post("busy", "busy", "accepted")
    post.clip.error = clipboard_win.ClipboardOverwritten("something else was copied right after ours")
    post.requester.request(confirm_row(row()))
    assert [post.requester.step(t).status for t in (0.0, 1.0, 2.0)] == ["waiting", "waiting", "com"]
    post.requester.cancel(3.0)
    assert post.by_clipboard == [True] and len(post.cancelled) == 1


@pytest.mark.parametrize("answer", ["finished", "cancelled", "not_received", "unknown", "no_listener", "opening"])
def test_no_answer_of_one_workstation_confirms_the_cancel_of_a_request_from_the_clipboard(answer) -> None:
    """Q01: decided here as well, whatever the link makes of the answers."""
    post = Post("no_listener")
    post.cancel_answer = answer
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "clipboard"
    assert post.requester.cancel(5.0) is False
    assert ("已開始開啟" if answer == "opening" else "未確認取消") in post.requester.cancel_warning
    # The same when the next order takes its place
    post.requester.request(confirm_row(row("1")))
    post.requester.step(6.0)
    post.requester.request(confirm_row(row("2")))
    assert post.requester.cancel_warning


@pytest.mark.parametrize("error", ["overwritten", "written, then sent again by hand"])
def test_order_that_has_been_on_the_clipboard_gets_no_new_id_by_itself(error) -> None:
    """Q08: another workstation may have taken the first one; it would search for the new id as well."""
    post = Post("busy", "cancelled")
    post.requester.request(confirm_row(row()))
    if error == "overwritten":
        post.clip.error = clipboard_win.ClipboardOverwritten("something else was copied right after ours")
        assert post.requester.step(0.0).status == "waiting"
    else:
        assert post.requester.step(0.0).status == "clipboard"
        post.requester.request(confirm_row(row()))
    delivery = post.requester.step(1.0)
    assert (delivery.status, delivery.uncertain) == ("failed", True) and "重送目前檢單" in delivery.reason
    assert not post.requester.pending and post.requester.step(2.0) is None and len(post.packets) == 2
    assert post.requester.cancel(3.0) is False and post.requester.cancel_warning  # still answered for


def test_order_from_the_clipboard_is_not_sent_again_when_it_is_opened_again() -> None:
    """Q08, whole service: given up after "cancelled", then left and opened once more."""
    s = Station("busy", "cancelled")
    s.post.cancel_answer = "cancelled"
    s.post.clip.error = clipboard_win.ClipboardOverwritten("something else was copied right after ours")
    s.run()
    s.row = row("1")
    assert s.run(5.0) == 2 and "核對左機病人" in s.said[-1][0]
    s.row = row("5", name="乳房超音波", code="U1")
    s.run()
    assert s.service.warnings
    s.row = row("1")
    assert s.run() == 0


def test_attempt_that_breaks_off_may_have_arrived() -> None:
    post = Post()
    post.requester._send_com = lambda _packet: 1 / 0
    post.requester._consumed = lambda _seq: False
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting"
    assert post.requester.step(20.0).uncertain
    assert post.requester.cancel(21.0) is False and post.requester.cancel_warning


def test_order_is_not_certainly_undelivered_while_an_earlier_request_for_it_is_out() -> None:
    post = Post("accepted", "no_listener")
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "com"
    post.requester._consumed = lambda _seq: False
    post.requester.request(confirm_row(row()))  # sent again by hand, and nothing gets through
    assert post.requester.step(1.0).status == "waiting"
    assert post.requester.step(17.0) == Delivery("failed", "剪貼簿有尚未處理的新內容", uncertain=True)


def test_a_cancel_that_fails_is_an_unconfirmed_one() -> None:
    post = Post("accepted")
    post.requester._cancel_com = lambda *_a: 1 / 0
    post.requester.request(confirm_row(row()))
    post.requester.step(0.0)
    assert post.requester.cancel(1.0) is False and post.requester.cancel_warning


@pytest.mark.parametrize("cancel_2", ["not_received", "unknown", "disabled", None])
def test_a_second_workstation_on_the_clipboard_keeps_the_cancel_unconfirmed(cancel_2) -> None:
    """P01, right PC and ports together: COM1 is busy, COM2 takes the text from the clipboard."""
    manager = SerialReceiverManager(lambda *_a: {})
    first, second = FakePort(manager, "COM1", "1" * 32, "busy"), FakePort(manager, "COM2", "2" * 32)
    first.cancel_answer, second.cancel_answer = "not_received", cancel_2
    post = Post()
    requester = ImageRequester(manager.send_search, lambda _seq: True, post.clip, cancel_com=manager.cancel_search)
    requester.request(confirm_row(row()))
    assert requester.step(0.0).status == "clipboard"
    assert requester.cancel(1.0) is False  # so it is not sent again by itself
    assert requester.cancel_warning and len(first.asked) == len(second.asked) == 1


# ---------------------------------------------------------------- service

NOTHING = {"ok": True, "rowFound": False}


class Station:
    def __init__(self, *statuses: str) -> None:
        self.post = Post(*(statuses or ("accepted",)))
        self.row, self.token, self.now = NOTHING, "t1", 0.0  # row None: RIS does not answer
        self.answer_s = 0.0
        self.said: list[tuple[str, bool]] = []
        self.service = ImageRequestService(
            self.post.requester, lambda text, problem: self.said.append((text, problem)),
            read_row=self._read, read_session=lambda: self.token, clock=lambda: self.now,
        )

    def _read(self):
        self.now += self.answer_s
        if self.row is None:
            raise OSError("RIS closed")
        return self.row

    def run(self, seconds: float = 2.0) -> int:
        before, end = len(self.post.packets), self.now + seconds
        while self.now < end:
            self.now += self.service.poll()
        return len(self.post.packets) - before


def test_service_sends_the_next_mammography_order_within_a_second() -> None:
    s = Station()
    s.post.cancel_answer = "finished"
    s.row = row("1")
    assert s.run() == 0
    s.row = row("2")
    assert s.run(1.0) == 1 and decode_request(s.post.packets[-1]).accession == "2001"
    s.row = row("3", name="乳房超音波", code="U1")
    assert s.run() == 0 and "不是乳攝" in s.said[-1][0]
    assert not any(ch in text for text, _ in s.said for ch in ("0012345", "2001"))


def test_service_ignores_a_reading_during_a_ris_restart() -> None:
    s = Station()
    s.run()
    tokens = iter(["t1", "t2"] * 100)
    s.service._read_session = lambda: next(tokens)
    s.row = row("1")
    assert s.run() == 0


@pytest.mark.parametrize("beginning", [None, row("1", rowMatchesVisible=False)], ids=["offline", "half loaded"])
def test_order_found_open_after_a_failed_first_reading_is_not_sent(beginning) -> None:
    s = Station()
    s.row = beginning
    s.run()
    s.row = row("1")
    assert s.run() == 0
    s.row = row("2")
    assert s.run() == 1


def test_waiting_request_is_not_sent_once_ris_shows_something_else() -> None:
    """A waits for the clipboard; RIS is already changing to B when the clipboard becomes free."""
    s = Station("no_listener")
    s.run()
    s.post.requester._consumed = lambda seq: False
    s.row = row("1")
    assert s.run() > 1 and s.post.requester.pending
    sent = len(s.post.packets)
    s.post.requester._consumed = lambda seq: True
    for reading in (row("2", rowMatchesVisible=False), None, NOTHING):
        s.row = reading
        s.run(1.0)
        assert len(s.post.packets) == sent and not s.post.clip.writes
    s.row = row("2")
    s.run()
    assert [decode_request(t).accession for t in s.post.clip.writes] == ["2001"]


def test_waiting_request_follows_a_ris_restart() -> None:
    s = Station("no_listener")
    s.run()
    s.post.requester._consumed = lambda seq: False
    s.row = row("1")
    s.run()
    s.token = "t2"
    assert s.run(1.0) > 1
    s.post.requester._consumed = lambda seq: True
    s.run()
    assert [decode_request(t).study_date for t in s.post.clip.writes] == ["2026-12-17"]


OTHER_DATE = {"examDate": "2026.12.18 09:00"}


@pytest.mark.parametrize("route", ["waiting", "com", "clipboard"])
def test_order_that_ris_shows_with_a_second_date_is_called_off_and_never_sent_with_it(route) -> None:
    """TC: the same order has one examination date. The other one is an anomaly, not a correction."""
    s = Station("accepted" if route == "com" else "no_listener")
    s.post.cancel_answer = "cancelled"
    s.run()
    s.post.requester._consumed = lambda seq: route != "waiting"
    s.row = row("1")
    s.run()
    s.post.requester._consumed = lambda seq: True
    sent = len(s.post.packets)
    s.row = row("1", **OTHER_DATE)
    s.run(5.0)
    assert len(s.post.packets) == sent and not s.post.requester.pending
    assert len(s.post.cancelled) == (route != "waiting")
    assert any("資料異常" in text and problem for text, problem in s.said)
    assert sum("資料異常" in text for text in s.service.warnings) == 1  # not at every reading
    assert any("未確認取消" in text for text in s.service.warnings) == (route == "clipboard")
    s.service.send_again()  # neither when asked for
    s.run()
    assert len(s.post.packets) == sent and "資料異常" in s.said[-1][0]


def test_order_opened_again_with_a_second_date_is_not_sent_until_ris_shows_the_first_one() -> None:
    s = Station()
    s.post.cancel_answer = "finished"
    s.run()
    for reading, sent in ((row("1"), 1), (row("2"), 1), (row("1", **OTHER_DATE), 0), (row("2"), 1),
                          (row("1", **OTHER_DATE), 0), (NOTHING, 0), (row("1"), 1)):
        s.row = reading
        assert s.run() == sent, reading
    assert {decode_request(p).study_date for p in s.post.packets} == {"2026-12-17"}


def test_unconfirmed_request_is_given_up_and_sent_when_opened_again() -> None:
    s = Station("no_listener")
    s.run()
    s.post.requester._consumed = lambda seq: False
    s.row = row("1")
    s.run()
    s.row = None
    s.run(30.0)
    assert not s.post.requester.pending and any(problem for _, problem in s.said)
    s.post.requester._consumed = lambda seq: True
    s.row = row("5", name="乳房超音波", code="U1")
    s.run()
    s.row = row("1")
    s.run()
    assert len(s.post.clip.writes) == 1


def test_slow_ris_still_needs_two_readings_apart() -> None:
    s = Station()
    s.run()
    s.answer_s, s.service._busy_poll_s = 1.0, 0.0
    s.row = row("1")
    s.service.poll()
    s.service.poll()
    assert not s.post.packets
    s.now += 0.3
    s.service.poll()
    assert len(s.post.packets) == 1


def test_leaving_for_another_kind_of_order_calls_off_the_search() -> None:
    s = Station()
    s.post.cancel_answer = "cancelled"
    s.run()
    s.row = row("1")
    assert s.run() == 1
    s.row = row("2", name="乳房超音波", code="U1")
    s.run()
    assert s.post.cancelled == [request_id_of(s.post.packets[0])]
    s.row = row("1")  # its images were never opened
    assert s.run() == 1


@pytest.mark.parametrize("answer", ["cancelled", "finished", "opening", "no_listener"])
def test_closing_the_order_in_ris_calls_off_its_search(answer) -> None:
    s = Station()
    s.post.cancel_answer = answer
    s.run()
    s.row = row("1")
    assert s.run() == 1
    s.row = None  # RIS does not answer: nobody knows, so nothing is called off
    s.run(5.0)
    assert not s.post.cancelled
    s.row = row("1")
    s.run()
    s.row = NOTHING
    s.run(1.5)
    assert s.post.cancelled == [request_id_of(s.post.packets[0])]
    assert s.said[-1][1] is (answer in ("opening", "no_listener"))
    s.run(5.0)
    # Nobody answered: repeated in the background, always for that one request
    assert len(s.post.cancelled) == 1 or (answer == "no_listener" and len(set(s.post.cancelled)) == 1)
    s.row = row("1")  # opened again: sent again only if its images were certainly not opened
    assert s.run() == (1 if answer == "cancelled" else 0)


@pytest.mark.parametrize("answer, warned", [("cancelled", False), ("finished", False), ("opening", True),
                                           ("no_listener", True), ("unknown", True)])
def test_next_mammography_order_calls_off_the_last_one_even_if_it_cannot_be_delivered(answer, warned) -> None:
    """M01: A was accepted. RIS changes to B, which neither COM nor the clipboard can deliver."""
    s = Station()
    s.post.cancel_answer = answer
    s.run()
    s.row = row("1")
    assert s.run() == 1
    s.post.statuses, s.post.clip.error = ["no_listener"], OSError("busy")
    s.said.clear()
    sent_before_cancel = []
    cancel = s.post.requester._cancel_com
    s.post.requester._cancel_com = lambda *a: sent_before_cancel.append(len(s.post.packets)) or cancel(*a)
    s.row = row("2")
    s.run(1.0)
    assert s.post.cancelled == [request_id_of(s.post.packets[0])] and sent_before_cancel == [1]
    assert s.post.requester.pending  # B is still being tried
    assert any(problem and "核對左機病人" in text for text, problem in s.said) is warned
    s.run(5.0)
    assert len(s.post.cancelled) == 1


def test_next_mammography_order_takes_the_last_text_back_from_the_clipboard_at_once() -> None:
    s = Station("no_listener")
    s.run()
    s.row = row("1")
    s.run(1.0)
    assert s.post.clip.text
    s.post.clip.error = OSError("busy")  # B cannot be written
    s.row = row("2")
    s.run(1.0)
    assert s.post.clip.text == "" and s.post.requester.pending
    s.post.clip.error = None  # nobody has read the clipboard we emptied, and nobody has to
    s.post.requester._consumed = lambda seq: False
    s.run(1.0)
    assert decode_request(s.post.clip.text).accession == "2001"


def test_ris_is_read_again_after_a_cancel_that_nobody_answered_for_a_while() -> None:
    s = Station()
    s.run()
    s.row = row("1")
    assert s.run() == 1

    def slow(_rid: str, _by_clipboard: bool) -> str:
        s.now += 0.8
        s.row = row("3", name="乳房超音波", code="U1")  # RIS moves on meanwhile
        return "no_listener"

    s.post.requester._cancel_com = slow
    s.row = row("2")
    assert s.run() == 0 and not s.post.requester.pending


def test_own_text_is_taken_back_as_soon_as_the_clipboard_is_free() -> None:
    post, busy = Post("no_listener"), [True]
    clear_if = post.clip.clear_if

    def clear(text, seq) -> int:
        if busy:
            raise OSError("busy")
        return clear_if(text, seq)

    post.clip.clear_if = clear
    post.requester.request(confirm_row(row()))
    post.requester.step(0.0)
    post.requester.cancel(1.0)
    assert post.requester.holds_clipboard
    busy.clear()
    post.requester.step(1.5)
    assert post.clip.text == "" and not post.requester.holds_clipboard


def test_closing_the_order_takes_its_request_back_from_the_clipboard() -> None:
    s = Station("no_listener")
    s.run()
    s.row = row("1")
    s.run(1.0)
    assert s.post.clip.text
    s.row = NOTHING
    s.run(1.5)
    assert s.post.clip.text == "" and len(s.post.clip.writes) == 1


def test_one_empty_reading_does_not_call_anything_off() -> None:
    s = Station()
    s.run()
    s.row = row("1")
    s.run()
    s.row = NOTHING
    s.service.poll()
    s.now += 0.15
    s.row = row("1")
    assert s.run() == 0 and not s.post.cancelled


def test_an_old_order_seen_once_more_does_not_send_its_waiting_request() -> None:
    """A waits for the clipboard; RIS changes to B, and one late reading still shows A."""
    s = Station("no_listener")
    s.run()
    s.post.requester._consumed = lambda seq: False
    s.row = row("1")
    s.run()
    sent = len(s.post.packets)
    s.post.requester._consumed = lambda seq: True
    for between in (None, row("2", rowMatchesVisible=False), row("2")):
        s.row = between
        s.service.poll()
        s.now += 0.3
        s.row = row("1")
        s.service.poll()
        s.now += 0.3
        assert len(s.post.packets) == sent and s.post.requester.pending
    s.service.poll()  # and the second reading, 0.3 s later, confirms it again
    assert len(s.post.packets) == sent + 1


def test_unanswered_request_that_is_given_up_is_not_sent_again_by_itself() -> None:
    s = Station("ack_timeout")
    s.run()
    s.post.requester._consumed = lambda seq: False
    s.row = row("1")
    s.run(17.0)
    assert not s.post.requester.pending and "未能確認左機" in s.said[-1][0] and s.said[-1][1]
    sent = len(s.post.packets)
    s.row = row("5", name="乳房超音波", code="U1")
    s.run()
    s.row = row("1")
    assert s.run() == 0 and len(s.post.packets) == sent


def test_status_says_whether_the_workstation_answered() -> None:
    for answer, expected in (("accepted", "左機已接受"), ("no_listener", "左機尚未確認")):
        s = Station(answer)
        s.run()
        s.row = row("1")
        s.run()
        assert expected in s.said[-1][0] and not s.said[-1][1]


def test_switching_off_while_ris_answers_sends_nothing_more() -> None:
    for switch_off in (False, True):
        s, off = Station(), []
        s.run()
        s.row = row("1")
        s.service.poll()
        s.now += 1.0  # the next reading confirms the order
        s.service._read_row = lambda: (off.append(True) if switch_off else None) or row("1")
        s.service.poll(lambda: bool(off))
        assert len(s.post.packets) == (0 if switch_off else 1) and not s.post.requester.pending


def test_leaving_an_undelivered_order_drops_it() -> None:
    s = Station("no_listener")
    s.run()
    s.post.requester._consumed = lambda seq: False
    s.row = row("1")
    assert s.run() > 1
    s.row = row("2", name="乳房超音波", code="U1")
    s.run()
    assert not s.post.requester.pending and s.run() == 0
    s.post.requester._consumed = lambda seq: True
    s.row = row("1")
    assert s.run() == 1 and s.post.clip.writes


def test_send_again_and_its_answer_for_other_orders() -> None:
    s = Station()
    s.row = row("1")
    s.run()
    s.service.send_again()
    assert s.run() == 1 and s.run() == 0
    s.row = row("2", name="乳房超音波", code="U1")
    s.run()
    s.said.clear()
    s.service._last_status = ""
    s.service.send_again()
    assert s.run() == 0 and "不是乳攝" in s.said[-1][0]


def test_service_thread_starts_stops_without_waiting_and_clears_the_clipboard() -> None:
    s = Station("no_listener")
    s.service._clock = time.monotonic
    s.service._poll_s = s.service._busy_poll_s = s.service._offline_poll_s = 0.01
    s.service.start()
    time.sleep(0.05)
    s.row = row("1")
    deadline = time.monotonic() + 3
    while not s.post.clip.writes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert s.post.clip.text
    started = time.monotonic()
    s.service.stop()
    assert time.monotonic() - started < 0.05 and not s.service.running
    s.service.wait_stopped(2.0)
    assert s.post.clip.text == ""


def test_switching_off_calls_off_the_last_search_and_says_when_nobody_confirms() -> None:
    s = Station()
    s.service._clock = time.monotonic
    s.service._poll_s = s.service._busy_poll_s = 0.01
    s.service.start()
    time.sleep(0.05)
    s.row = row("1")
    deadline = time.monotonic() + 3
    while not s.post.packets and time.monotonic() < deadline:
        time.sleep(0.01)
    # Another program holds the clipboard for a moment when our older text has to go
    s.post.requester._own = ("old", 1, float("inf"))
    tries = []

    def clear_if(_text, _seq) -> int:
        tries.append(True)
        if len(tries) < 3:
            raise OSError("busy")
        return 2

    s.post.clip.clear_if = clear_if
    s.service.stop()
    s.service.wait_stopped(3.0)
    assert s.post.cancelled == [request_id_of(s.post.packets[0])]
    assert "未確認取消" in s.said[-1][0] and s.said[-1][1]
    assert len(tries) == 3 and not s.post.requester.holds_clipboard
    assert s.service.finished and s.service.warnings == (s.said[-1][0],)


def test_text_that_cannot_be_taken_back_at_the_end_is_said(monkeypatch) -> None:
    import app.image_request as module

    s = Station()
    s.service._clock = time.monotonic
    s.post.requester._own = ("old", 1, float("inf"))

    def busy(_text, _seq) -> int:
        raise OSError("busy")

    s.post.clip.clear_if = busy
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=lambda _s: None, monotonic=time.monotonic))
    s.service.start()
    s.service.stop()
    assert s.service.wait_stopped(3.0) and "剪貼簿" in s.service.warnings[0] and s.said[-1][1]


# ---------------------------------------------------------------- application


def test_off_by_default() -> None:
    assert rp_config.DEFAULT_CONFIG["auto_retrieval"] is False
    assert no_com("x").ok is False


@pytest.fixture
def make_controller(monkeypatch, tmp_path):
    from app import main as rp_main
    from PySide6.QtWidgets import QApplication

    qapp = QApplication.instance() or QApplication([])

    class SharedApplication:
        """The controller wants to create the application; the test process already has it."""

        instance = staticmethod(lambda: qapp)

        def __new__(cls, *_args):
            return qapp

    monkeypatch.setattr("PySide6.QtWidgets.QApplication", SharedApplication)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(rp_main, "SerialReceiverManager", lambda *a, **k: SimpleNamespace(
        start=lambda: None, stop=lambda: None, reconfigure=lambda *a: None,
        send_search=lambda packet: SearchSendResult("accepted", "COM5"),
        cancel_search=lambda request_id, by_clipboard: "cancelled",
        peers=lambda: [], stats=lambda: {}, active_ports=lambda: [], ask=lambda *_a, **_k: []))
    monkeypatch.setattr(rp_main.ris_bridge_setup, "ris_agent_auto_install_enabled", lambda *_a: False)
    monkeypatch.setattr(rp_main.RightPcController, "_refresh_priors", lambda self: None)
    monkeypatch.setattr(mammo_ris_inject, "STATE_FILE", str(tmp_path / "missing.json"))
    made = []

    def make():
        made.append(rp_main.RightPcController(minimized=True))
        return made[-1]

    yield make
    monkeypatch.setattr(qapp, "quit", lambda: None, raising=False)
    for ctrl in made:
        monkeypatch.setattr(ctrl, "_warn_before_quit", lambda _text: None)
        ctrl._image_service.stop()
        ctrl._image_service.wait_stopped(5.0)
        ctrl.quit()  # nothing more when the test has done so
        ctrl.window.close()


@pytest.mark.parametrize("ending", ["confirmed", "opening", "timeout"])
def test_quitting_shows_what_became_of_the_last_search_before_everything_closes(
        make_controller, monkeypatch, ending) -> None:
    """M05: a tray notification at that moment would vanish with the tray icon."""
    from app import main as rp_main
    from PySide6.QtWidgets import QApplication

    qapp, ctrl, order = QApplication.instance(), make_controller(), []
    warning = "取消時左機已開始開啟上一筆影像"
    service = SimpleNamespace(stop=lambda: order.append("stop"), finished=False, warnings=(), running=False,
                              wait_stopped=lambda _s: True)
    service.acknowledge = lambda count: setattr(service, "warnings", service.warnings[count:])
    monkeypatch.setattr(ctrl, "_image_service", service)
    monkeypatch.setattr(ctrl._serial_mgr, "stop", lambda: order.append("COM closed"))
    monkeypatch.setattr(ctrl.tray, "hide", lambda: order.append("tray hidden"))
    monkeypatch.setattr(ctrl.tray, "showMessage", lambda *_a: order.append("balloon"))
    monkeypatch.setattr(ctrl, "_warn_before_quit", lambda text: order.append(text))
    monkeypatch.setattr(qapp, "quit", lambda: order.append("quit"), raising=False)
    now = [100.0]
    monkeypatch.setattr(rp_main, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))

    ctrl.quit()
    ctrl.quit()  # impatient
    ctrl._finish_quit()
    assert order == ["stop"] and ctrl._quit_timer.isActive()  # the event loop goes on
    box = {"done": SimpleNamespace(set=lambda: order.append("refused")), "result": None}
    ctrl._handle_serial_payload_ui("COM5", "a report", box)
    assert box["result"]["status"] == "error" and order.pop() == "refused"
    if ending == "timeout":
        now[0] += rp_main.QUIT_WAIT_S
    else:
        service.finished = True
        service.warnings = (warning,) if ending == "opening" else ()
        ctrl._show_image_status(warning, True)
    ctrl._finish_quit()
    said = {"confirmed": [], "opening": [warning], "timeout": [rp_main.QUIT_UNCONFIRMED]}[ending]
    assert order == ["stop", *said, "COM closed", "tray hidden", "quit"] and not ctrl._quit_timer.isActive()
    log = rp_main.data_dir() / "image-request-warnings.log"
    assert (log.read_text("utf-8").count("\n") if log.exists() else 0) == len(said)


def test_quitting_with_a_real_service_calls_off_the_search_while_com_is_open(make_controller, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    qapp, ctrl, order = QApplication.instance(), make_controller(), []
    monkeypatch.setattr(ctrl._serial_mgr, "cancel_search", lambda *_a: order.append("cancel") or "no_listener")
    monkeypatch.setattr(ctrl._serial_mgr, "stop", lambda: order.append("COM closed"))
    monkeypatch.setattr(ctrl, "_warn_before_quit", lambda text: order.append(text))
    monkeypatch.setattr(qapp, "quit", lambda: order.append("quit"), raising=False)
    requester = ctrl._image_service._requester
    requester.request(confirm_row(row()))
    requester.step(time.monotonic())
    ctrl._toggle_images(True)
    ctrl.quit()
    deadline = time.monotonic() + 5
    while "quit" not in order and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert order[0] == "cancel" and "未確認取消" in order[1] and order[2:] == ["COM closed", "quit"]


@pytest.mark.parametrize("answer, expected", [("opening", "已開始開啟"), ("no_listener", "未確認取消")])
def test_quitting_while_the_last_order_is_being_called_off_does_not_lose_its_warning(
        make_controller, monkeypatch, answer, expected) -> None:
    """P02: A is searched for and RIS changes to B; "quit" comes before the workstation has answered."""
    from app import main as rp_main
    from PySide6.QtWidgets import QApplication

    qapp, ctrl, order, asked = QApplication.instance(), make_controller(), [], threading.Event()
    may_answer = threading.Event()

    def cancel(*_a) -> str:
        asked.set()
        may_answer.wait(5)
        return answer

    monkeypatch.setattr(ctrl._serial_mgr, "cancel_search", cancel)
    monkeypatch.setattr(ctrl._serial_mgr, "stop", lambda: order.append("COM closed"))
    monkeypatch.setattr(ctrl.tray, "showMessage", lambda *_a: order.append("balloon"))
    monkeypatch.setattr(ctrl, "_warn_before_quit", lambda text: order.append(text))
    monkeypatch.setattr(qapp, "quit", lambda: order.append("quit"), raising=False)
    service, reading = ctrl._image_service, [NOTHING]
    service._read_row, service._read_session = lambda: reading[0], lambda: "t1"
    service._poll_s = service._busy_poll_s = 0.01

    def until(condition) -> None:
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert condition()

    ctrl._toggle_images(True)
    until(lambda: service._last_status)
    reading[0] = row("1")
    until(lambda: service._requester._handed)
    reading[0] = row("2")
    until(asked.is_set)
    ctrl.quit()
    assert order == []
    may_answer.set()
    until(lambda: "quit" in order)
    assert len(order) == 3 and expected in order[0] and order[1:] == ["COM closed", "quit"]
    assert expected in (rp_main.data_dir() / "image-request-warnings.log").read_text("utf-8")


def test_warning_stays_until_the_user_acknowledges_it(make_controller, monkeypatch) -> None:
    """Q02: that a notification was put up, however long ago, does not mean that anybody has read it."""
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtTest import QTest

    ctrl, balloons = make_controller(), []
    monkeypatch.setattr(ctrl.tray, "showMessage", lambda _title, text: balloons.append(text))
    service = ctrl._image_service
    for text in ("one", "two", "one"):  # the last one about yet another order
        service._warn(text)
    QCoreApplication.processEvents()
    box = ctrl._image_box
    assert balloons == ["one", "two", "one"] and box.isVisible() and box.text() == "one（2 次）\ntwo"
    assert box.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) and not box.isModal()
    assert box.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    QTest.keyClick(box, Qt.Key.Key_Return)  # meant for the report that is being typed
    QTest.keyClick(box, Qt.Key.Key_Space)
    QTest.qWait(50)
    assert box.isVisible() and len(service.warnings) == 3

    late = threading.Thread(target=service._warn, args=("three",))  # as the service does it
    late.start()
    late.join()  # just before the click, and not on the screen yet
    box.buttons()[0].click()
    assert service.warnings == ("three",) and ctrl._image_box.text() == "three"
    QCoreApplication.processEvents()
    ctrl._image_box.buttons()[0].click()
    assert service.warnings == () and ctrl._image_box is None


@pytest.fixture
def quitting(make_controller, monkeypatch):
    """A controller with a service that ends when the test says so, and what the user gets to see."""
    from app import main as rp_main
    from PySide6.QtWidgets import QApplication

    qapp, ctrl, now = QApplication.instance(), make_controller(), [100.0]
    service, shown = ctrl._image_service, []
    ended = threading.Event()
    service._thread = SimpleNamespace(is_alive=lambda: not ended.is_set(), join=lambda _s: None)
    monkeypatch.setattr(rp_main, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    monkeypatch.setattr(ctrl.tray, "showMessage", lambda *_a: None)
    monkeypatch.setattr(ctrl, "_warn_before_quit", lambda text: shown.append(text))
    monkeypatch.setattr(qapp, "quit", lambda: shown.append("quit"), raising=False)

    def logged() -> str:
        path = rp_main.data_dir() / "image-request-warnings.log"
        return path.read_text("utf-8") if path.exists() else ""

    yield SimpleNamespace(ctrl=ctrl, service=service, now=now, shown=shown, ended=ended, logged=logged,
                          events=qapp.processEvents)
    service._thread = None


def test_quitting_five_seconds_after_a_warning_that_nobody_acknowledged_shows_it_again(quitting) -> None:
    """Q02: the cancel of the next order is still being waited for when six seconds have passed."""
    q = quitting
    q.service._warn("A")
    q.service._warn("B")
    q.events()
    box = q.ctrl._image_box
    q.now[0] += 5
    q.ctrl.quit()
    assert not box.isVisible() and q.service.warnings == ("A", "B")  # closed, not acknowledged
    q.now[0] += 3
    q.events()
    assert q.ctrl._finish_quit() is False and q.shown == []
    q.service._warn("C")
    q.ended.set()
    assert q.ctrl._finish_quit() is True
    assert q.shown == ["A\nB\nC", "quit"] and "A；B；C" in q.logged()


def test_warning_that_comes_while_the_last_one_is_read_is_shown_as_well(quitting) -> None:
    from app import main as rp_main

    q = quitting

    def read(text: str) -> None:
        q.shown.append(text)
        if len(q.shown) == 1:  # the service took too long; now it is done
            q.service._warn("late")
            q.ended.set()

    q.ctrl._warn_before_quit = read
    q.service._warn("A")
    q.ctrl.quit()
    q.now[0] += rp_main.QUIT_WAIT_S
    q.ctrl._finish_quit()
    assert q.shown == ["A\n" + rp_main.QUIT_UNCONFIRMED, "late", "quit"] and "late" in q.logged()


def test_windows_shutting_down_while_quitting_still_writes_everything_down(quitting, monkeypatch) -> None:
    """The event loop ends while quit() waits for the service: nobody comes to _finish_quit() any more."""
    q, closed = quitting, []
    monkeypatch.setattr(q.ctrl._serial_mgr, "stop", lambda: closed.append(True))
    q.service._warn("A")
    q.ctrl.quit()
    monkeypatch.setattr(q.ctrl.qt_app, "exec", lambda: 0, raising=False)
    q.ended.set()
    assert q.ctrl.run() == 0
    assert "A" in q.logged() and closed == [True]


def test_controller_wiring(make_controller, monkeypatch, tmp_path) -> None:
    from app import main as rp_main
    from PySide6.QtWidgets import QApplication

    qapp, ctrl = QApplication.instance(), make_controller()
    try:
        assert not ctrl._image_service.running and not ctrl._image_toggle.isChecked()
        ctrl._toggle_images(True)
        assert ctrl._image_service.running and rp_config.load_config()["auto_retrieval"] is True
        ctrl._on_config_saved({**rp_config.DEFAULT_CONFIG, "theme": "dark"})  # older copy from the settings window
        assert ctrl._image_service.running and ctrl.config["auto_retrieval"] is True

        assert ctrl._send_search_by_com("x").ok and ctrl._cancel_search_by_com("x") == "cancelled"
        assert ctrl._image_service._requester._cancel_com("x", True) == "cancelled"
        ctrl.config["serial_enabled"] = False
        assert not ctrl._send_search_by_com("x").ok and ctrl._cancel_search_by_com("x") == "no_listener"

        reads = iter([OSError("busy"), "copied text"])

        def read() -> str:
            value = next(reads)
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(rp_main, "get_clipboard_text", read)
        ctrl._clip_done_seq = 5
        ctrl._poll_clipboard()
        assert ctrl._clip_done_seq == 5  # not looked at yet
        ctrl._poll_clipboard()
        assert ctrl._clip_done_seq == -1 and ctrl._clipboard_consumed(-1) is True
        assert ctrl._clipboard_consumed(7) is False
        ctrl.config["auto_clipboard"] = False
        assert ctrl._clipboard_consumed(7) is None
        ctrl._toggle_images(False)
        assert not ctrl._image_service.running and ctrl._image_status.text() == "未啟用"

        def full_disk(_config) -> None:
            raise OSError("disk full")

        warned = []
        monkeypatch.setattr(ctrl.tray, "showMessage", lambda *a: warned.append(a))
        ctrl._toggle_images(True)
        with monkeypatch.context() as broken:
            broken.setattr(rp_main, "save_config", full_disk)
            ctrl._toggle_images(False)
        assert not ctrl._image_service.running and len(warned) == 1
        ctrl._show_image_status("左機未確認取消", True)  # said by the last search after switching off
        assert len(warned) == 2 and ctrl._image_status.text() == "未啟用"

        # The event loop ends by itself (Windows shuts down): nothing to show, but it is written down
        order = []
        with monkeypatch.context() as closing:
            closing.setattr(ctrl, "_image_service", SimpleNamespace(
                stop=lambda: order.append("no more requests"), warnings=(),
                wait_stopped=lambda _s: order.append("called off") or False))
            closing.setattr(ctrl._serial_mgr, "stop", lambda: order.append("COM closed"))
            closing.setattr(qapp, "exec", lambda: 0, raising=False)
            assert ctrl.run() == 0 and order == ["no more requests", "called off", "COM closed"]
        assert rp_main.QUIT_UNCONFIRMED in rp_main.data_dir().joinpath("image-request-warnings.log").read_text("utf-8")
        ctrl._closing = False
    finally:
        for timer in (ctrl._clip_timer, ctrl._ris_timer):
            timer.stop()


def test_bridge_row_reader_uses_the_selectors(monkeypatch, tmp_path) -> None:
    calls = []
    monkeypatch.setattr(mammo_ris_inject, "_request", lambda cmd, timeout=4.0, **p: calls.append((cmd, p)) or row())
    monkeypatch.setattr(mammo_ris_inject, "load_selectors", lambda: {"patientPath": "P", "accessionPath": "A"})
    assert mammo_ris_inject.read_worklist_row()["ok"]
    assert calls == [("read_worklist_row", {"patientPath": "P", "accessionPath": "A"})]
    state = tmp_path / "state.json"
    monkeypatch.setattr(mammo_ris_inject, "STATE_FILE", str(state))
    assert mammo_ris_inject.bridge_session() == ""
    state.write_text('{"port": 1, "token": "abc"}', encoding="utf-8")
    assert mammo_ris_inject.bridge_session() == "abc"
