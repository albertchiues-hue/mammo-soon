"""Right PC: order classification, change detection, and COM-first delivery to the workstation."""

from __future__ import annotations

import time
from types import SimpleNamespace

import app.config as rp_config
import pytest
from app.image_request import ImageRequester, ImageRequestService, no_com
from app.ris_orders import OrderWatcher, confirm_row, is_mammography_order
from bridge import mammo_ris_inject

from workstation import clipboard_win
from workstation.search_packet import decode_request, request_id_of
from workstation.serial_link import SearchSendResult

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

    def __init__(self, first=None) -> None:
        self.watcher, self.now, self.sent = OrderWatcher(), 0.0, []
        self.show(first, 0.5)

    def show(self, reading, seconds: float = 2.0) -> list[str]:
        order = confirm_row(reading, "s1") if reading else None
        before = len(self.sent)
        for _ in range(round(seconds / 0.1)):
            self.now += 0.1
            ready = self.watcher.observe(order, self.now)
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

    def replace(self, text: str, expected_seq: int) -> int:
        if self.error:
            raise self.error
        if self.seq != expected_seq:
            raise clipboard_win.ClipboardChanged("changed")
        self.copy(text)
        self.writes.append(text)
        return self.seq

    def clear_if(self, text: str, expected_seq: int) -> bool:
        if (self.text, self.seq) != (text, expected_seq):
            return False
        self.copy("")
        return True


class Post:
    def __init__(self, *statuses: str, consumed=lambda seq: True) -> None:
        self.statuses, self.packets, self.clip = list(statuses), [], Clip()
        self.requester = ImageRequester(self._com, consumed, self.clip)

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
    "status", ["disabled", "no_listener", "write_failed", "ack_timeout", "paused", "busy", "invalid", "error"]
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
    post = Post("disabled", consumed=lambda seq: None)
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting"
    post.clip.copy("something new")
    assert post.requester.step(1.9).status == "waiting"
    assert post.requester.step(3.0).status == "waiting"
    assert post.requester.step(4.0).status == "clipboard"


@pytest.mark.parametrize("error", [OSError("busy"), clipboard_win.ClipboardChanged("changed")])
def test_clipboard_errors_are_retried_then_given_up(error) -> None:
    post = Post("disabled")
    post.clip.error = error
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "waiting"
    assert post.requester.step(15.0).status == "failed" and not post.requester.pending


def test_own_text_is_cleared_after_30_seconds_but_nobody_elses() -> None:
    post = Post("disabled")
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


def test_next_order_may_replace_our_own_unread_text_and_gets_a_new_id() -> None:
    post = Post("disabled", consumed=lambda seq: seq == 10)
    post.requester.request(confirm_row(row("1")))
    assert post.requester.step(0.0).sent
    post.requester.request(confirm_row(row("2")))
    assert post.requester.step(1.0).sent
    first, second = post.clip.writes
    assert request_id_of(first) != request_id_of(second) and decode_request(second).accession == "2001"


# ---------------------------------------------------------------- service


class Station:
    def __init__(self, *statuses: str) -> None:
        self.post = Post(*(statuses or ("accepted",)))
        self.row, self.token, self.now = None, "t1", 0.0
        self.said: list[tuple[str, bool]] = []
        self.service = ImageRequestService(
            self.post.requester, lambda text, problem: self.said.append((text, problem)),
            read_row=self._read, read_session=lambda: self.token,
        )

    def _read(self):
        if self.row is None:
            raise OSError("RIS closed")
        return self.row

    def run(self, seconds: float = 2.0) -> int:
        before, end = len(self.post.packets), self.now + seconds
        while self.now < end:
            self.now += self.service.poll(self.now)
        return len(self.post.packets) - before


def test_service_sends_the_next_mammography_order_within_a_second() -> None:
    s = Station()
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
    s = Station("disabled")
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


# ---------------------------------------------------------------- application


def test_off_by_default() -> None:
    assert rp_config.DEFAULT_CONFIG["auto_retrieval"] is False
    assert no_com("x").ok is False


def test_controller_wiring(monkeypatch, tmp_path) -> None:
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
        send_search=lambda packet: SearchSendResult("accepted", "COM5")))
    monkeypatch.setattr(rp_main.ris_bridge_setup, "ris_agent_auto_install_enabled", lambda *_a: False)
    monkeypatch.setattr(rp_main.RightPcController, "_refresh_priors", lambda self: None)
    monkeypatch.setattr(mammo_ris_inject, "STATE_FILE", str(tmp_path / "missing.json"))
    ctrl = rp_main.RightPcController(minimized=True)
    try:
        assert not ctrl._image_service.running and not ctrl._image_toggle.isChecked()
        ctrl._toggle_images(True)
        assert ctrl._image_service.running and rp_config.load_config()["auto_retrieval"] is True
        ctrl._on_config_saved({**rp_config.DEFAULT_CONFIG, "theme": "dark"})  # older copy from the settings window
        assert ctrl._image_service.running and ctrl.config["auto_retrieval"] is True

        assert ctrl._send_search_by_com("x").ok
        ctrl.config["serial_enabled"] = False
        assert not ctrl._send_search_by_com("x").ok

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
    finally:
        for timer in (ctrl._clip_timer, ctrl._ris_timer):
            timer.stop()
        monkeypatch.setattr(qapp, "quit", lambda: None, raising=False)
        ctrl.quit()
        ctrl.window.close()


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
