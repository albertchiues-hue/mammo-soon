"""What the two programs tell each other over the COM line besides findings and searches.

Four rules hold throughout: no answer over COM never keeps images from being opened, findings left on the
workstation only bring a warning, an older workstation is still sent searches, and an open port does not mean
that searches are taken.
"""

from __future__ import annotations

import gc
import json
import re
import threading
import time
from types import SimpleNamespace

import pytest
from fake_securview import FakeSecurView, LineReader, calibration
from PySide6.QtWidgets import QApplication
from test_auto_retrieval import packet, rig  # noqa: F401  (a fixture)
from test_image_request import NOTHING, Post, Station, make_controller, row  # noqa: F401
from test_search_link import Bench, Cable, new_request, wait_for
from test_serial_link import MockSerialBus

from app import left_pc
from app.com_answers import PART_LENGTH, CaseAnswers, compare_case, draft_summary
from app.ris_orders import confirm_row
from bridge import mammo_ris_inject, prior_comparison
from workstation import __version__, link_health, search_packet
from workstation.com_answers import Entry, ResultReporter, answer_screen, answer_status, compare_screen
from workstation.link_health import LinkStats, add_check, check
from workstation.local_search import LocalSearch, SearchOutcome
from workstation.ris_check import RisCheck, RisView
from workstation.search_order_store import NewestSearch, SearchOrderStore
from workstation.search_packet import SearchRequest, decode_request, encode_request, origin_of, request_id_of
from workstation.search_receiver import SearchReceiver
from workstation.serial_link import (
    LeftAnswer, LeftPeer, Peer, SerialChannel, SerialReceiverManager, WorkstationComLink, encode_frame,
)

PATIENT = "0012345"


@pytest.fixture(autouse=True)
def no_collection_on_other_threads():
    """As in test_auto_retrieval.rig: Qt objects left over from other tests must not be destroyed there."""
    gc.collect()
    gc.disable()
    yield
    gc.enable()


@pytest.fixture
def cable():
    c = Cable()
    yield c
    c.close()


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def process_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    return bool(condition())


class OldLeft:
    """The workstation as it was before these features, spoken by hand."""

    def __init__(self, bus: MockSerialBus) -> None:
        self.port = bus.make_factory("left")("COM5")
        self.got: list[dict] = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        last = 0.0
        while not self.stop.is_set():
            if time.monotonic() - last > 0.05:
                last = time.monotonic()
                self.send(type="ping", listening=True, session="a" * 32, n=1)
            line = self.port.read_line(0.02)
            if line:
                msg = json.loads(line)
                self.got.append(msg)
                if msg["type"] == "search":
                    self.send(type="search_ack", id=msg["id"], n=msg["n"], status="accepted", session="a" * 32)

    def send(self, **frame) -> None:
        self.port.write_line(json.dumps({"mammo_serial": 1, **frame}))

    def close(self) -> None:
        self.stop.set()
        self.thread.join(1.0)
        self.port.close()


class OldRight:
    """The right PC as it was before: a pong without version or features, and no idea of questions."""

    def __init__(self, bus: MockSerialBus) -> None:
        self.port = bus.make_factory("right")("COM6")
        self.got: list[dict] = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stop.is_set():
            line = self.port.read_line(0.02)
            if not line:
                continue
            msg = json.loads(line)
            self.got.append(msg)
            if msg["type"] == "ping":
                self.send(type="pong", app="MammoSoonRight", n=msg.get("n"), clock=search_packet.utc_ticks())
            elif msg["type"] == "payload":
                self.send(type="ack", id=msg["id"], status="applied", risPid=PATIENT)

    def send(self, **frame) -> None:
        self.port.write_line(json.dumps({"mammo_serial": 1, **frame}))

    def close(self) -> None:
        self.stop.set()
        self.thread.join(1.0)
        self.port.close()


# ---------------------------------------------------------------- F1: connected, but not taking searches


def test_kept_connection_does_not_take_searches(cable) -> None:
    cable.left.keep_connected("auto")
    assert wait_for(cable.right.peers)
    left = cable.right.peers()[0]
    assert (left.peer.version, left.peer.state, left.listening) == (__version__, "off", False)
    assert cable.right.listening_ports() == [] and cable.left.listening_port == ""
    # Nor does it when a search is sent all the same
    result = cable.right.send_search(encode_request(new_request()))
    assert (result.status, result.port, result.uncertain) == ("disabled", "COM6", False)
    channel = cable.right._open_ports["COM6"].channel
    reply = channel.request({"mammo_serial": 1, "type": "search", "id": "x", "n": 5, "packet": "p"},
                            lambda m: m.get("type") == "search_ack", 1.0)
    assert reply["status"] == "disabled"


def test_switching_receiving_on_and_off_keeps_the_port_and_tells_the_right_pc(cable) -> None:
    cable.left.keep_connected("auto")
    assert wait_for(cable.right.peers)
    channel = cable.left._channel
    cable.left.start_listening(lambda _p: "accepted")
    assert wait_for(cable.right.listening_ports)
    cable.left.stop_listening()
    assert wait_for(lambda: not cable.right.listening_ports())
    assert cable.left._channel is channel and channel.is_open and cable.right.peers()
    cable.left.keep_connected(None)
    assert wait_for(lambda: not cable.right.peers()) and wait_for(lambda: cable.left._channel is None)


def test_kept_connection_comes_back_after_the_cable_was_unplugged(cable) -> None:
    cable.left.keep_connected("auto")
    assert wait_for(cable.right.peers) and wait_for(lambda: cable.left.stats["connections"])
    cable.bus.unplug("COM5", "COM6")
    assert wait_for(lambda: not cable.right.peers())
    cable.bus.connect("COM5", "COM6")
    assert wait_for(cable.right.peers) and wait_for(lambda: cable.left.stats["reconnects"])  # it counts after the answer


def test_report_uses_the_kept_port_and_leaves_it_open(cable) -> None:
    from test_search_link import REPORT

    cable.left.keep_connected("auto")
    assert wait_for(cable.right.peers)
    opened = cable.bus.open_counts["left:COM5"]
    assert cable.left.send_payload(REPORT).ok and cable.reports
    assert cable.bus.open_counts["left:COM5"] == opened and cable.left._channel.is_open


def test_the_right_pc_shows_what_the_workstation_does() -> None:
    def left(state="off", version="9.9", listening=False):
        return LeftPeer("COM3", Peer(version, frozenset(), state), listening)

    said = left_pc.describe_left
    assert "未連線" in said([]) and "停用" in said([], enabled=False)
    for state, text in (("off", "接收關閉"), ("ready", "接收中"), ("busy", "忙碌"), ("paused", "暫停接收")):
        assert text in said([left(state)]) and "在線" in said([left(state)])
    assert "舊版" in said([left(version="", state="", listening=True)])


# ---------------------------------------------------------------- old and new versions together


def test_older_workstation_is_sent_searches_and_only_reminded_of(make_controller, monkeypatch) -> None:  # noqa: F811
    """Decision 3: an older workstation does not stop automatic retrieval."""
    bus = MockSerialBus()
    bus.connect("COM5", "COM6")
    right = SerialReceiverManager(lambda *_a: {}, port_factory=bus.make_factory("right"),
                                  port_lister=lambda: bus.listed_ports("right"), scan_interval_s=0.05)
    old = OldLeft(bus)
    right.start()
    try:
        assert wait_for(right.listening_ports)
        assert right.peers()[0].peer.old
        search = encode_request(new_request())
        assert right.send_search(search).status == "accepted"
        # Nothing it cannot read, and no question
        assert {m["type"] for m in old.got} == {"pong", "search"}
        assert all(set(m) <= {"mammo_serial", "type", "app", "n", "clock", "id", "packet"} for m in old.got)
        assert right.ask("status", 0.5) == [LeftAnswer("COM6", None, old=True)]
        assert not any(m["type"] == "ask" for m in old.got)

        ctrl, balloons = make_controller(), []
        monkeypatch.setattr(ctrl.tray, "showMessage", lambda _title, text, *_a: balloons.append(text))
        monkeypatch.setattr(ctrl, "_serial_mgr", right)
        ctrl._refresh_left()
        ctrl._refresh_left()
        assert balloons == [left_pc.OLD_LEFT] and "照常" in left_pc.OLD_LEFT
        assert ctrl._send_search_by_com(encode_request(new_request())).ok
    finally:
        right.stop()
        old.close()


def test_older_right_pc_is_asked_nothing_and_still_gets_reports() -> None:
    from test_search_link import REPORT

    bus = MockSerialBus()
    bus.connect("COM5", "COM6")
    old = OldRight(bus)
    left = WorkstationComLink(port_factory=bus.make_factory("left"), port_lister=lambda: bus.listed_ports("left"),
                              heartbeat_s=0.05, rescan_s=0.05)
    clocks = []
    left.on_right_clock = lambda ticks, delay: clocks.append(ticks)
    left.on_right_order = lambda *_a: pytest.fail("it does not say so")
    try:
        left.keep_connected("auto")
        assert wait_for(lambda: left.peer is not None and clocks)
        assert left.peer.old and left.ask("open", 0.5, id="x") is None
        assert left.send_payload(REPORT).ok
        assert {m["type"] for m in old.got} == {"ping", "payload"}
        assert not any("crc" in m or "q" in m for m in old.got)
    finally:
        left.close()
        old.close()


# ---------------------------------------------------------------- F11: damaged lines


class Noise:
    """Changes one character in chosen lines on their way."""

    def __init__(self, factory, spoil) -> None:
        self._factory, self._spoil = factory, spoil

    def __call__(self, port, baudrate=115200):
        real, spoil = self._factory(port, baudrate), self._spoil
        write = real.write_line
        real.write_line = lambda text: write(spoil(text))
        return real


def test_check_value_finds_a_changed_digit() -> None:
    text = add_check(encode_frame({"type": "payload", "size": "1.2", "名": "側"}))
    assert json.loads(text)["size"] == "1.2" and check(text) is True
    assert check(text.replace("1.2", "1.3")) is False
    assert check('{"type":"ping"}') is None


def test_damaged_findings_are_not_taken_and_come_again_once() -> None:
    from test_search_link import REPORT

    spoiled = []

    def spoil(text: str) -> str:
        if '"type":"payload"' in text and not spoiled:
            spoiled.append(text)
            return text.replace('1.2', '1.3', 1)
        return text

    bus, got = MockSerialBus(), []
    bus.connect("COM5", "COM6")
    right = SerialReceiverManager(lambda _p, raw: got.append(raw) or {"status": "applied"},
                                  port_factory=bus.make_factory("right"),
                                  port_lister=lambda: bus.listed_ports("right"), scan_interval_s=0.05)
    left = WorkstationComLink(port_factory=Noise(bus.make_factory("left"), spoil),
                              port_lister=lambda: bus.listed_ports("left"))
    right.start()
    try:
        assert wait_for(lambda: right._open_ports)
        assert left.send_payload(REPORT).status == "applied"
        assert spoiled and got == [REPORT]
        assert right.stats()["COM6"]["bad_lines"] == 1 and left.stats["resent"] == 1
    finally:
        left.close()
        right.stop()


class Wire:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def write_line(self, text: str) -> None:
        self.lines.append(text)

    def close(self) -> None:
        pass


def test_lost_line_is_repeated_but_nothing_is_taken_twice() -> None:
    ours, theirs = SerialChannel("A", Wire()), SerialChannel("B", Wire())
    ours.peer_checks = theirs.peer_checks = True
    for number in range(3):
        ours.send({"type": "search", "id": str(number)})
    first, second, third = ours._ser.lines
    assert theirs.accept(first)["id"] == "0"
    assert theirs.accept(second.replace('"1"', '"7"')) is None  # damaged
    assert theirs.accept(third)["id"] == "2"  # sent before the damage was known
    ours.accept(theirs._ser.lines[-1])  # "nack"
    again = ours._ser.lines[3:]
    assert again == [second, third]
    assert [m and m["id"] for m in map(theirs.accept, again)] == ["1", None]
    # No more than twice, and heartbeats not at all
    ours.send({"type": "ping"})
    for _ in range(4):
        ours.accept(add_check(encode_frame({"type": "nack", "after": ""})))
    assert ours._ser.lines.count(second) == 3 and sum('"ping"' in line for line in ours._ser.lines) == 1


def test_two_sides_on_a_dead_line_do_not_answer_each_other_for_ever() -> None:
    channel = SerialChannel("A", Wire())
    channel.accept("garbage")
    assert not channel._ser.lines  # nobody known there: may be another device
    channel.peer_checks = True
    for _ in range(200):
        channel.accept('{"type":"nack","after":"","crc":"00000000"}')
    assert 0 < len(channel._ser.lines) <= 20


def test_reopened_port_starts_a_new_count() -> None:
    receiver = SerialChannel("B", Wire())
    receiver.peer_checks = True
    for _ in range(2):  # the other side closes and opens its port; ours stays open
        sender = SerialChannel("A", Wire())
        sender.peer_checks = True
        sender.send({"type": "search", "id": "x"})
        assert receiver.accept(sender._ser.lines[0])["id"] == "x"


# ---------------------------------------------------------------- F2: findings left on the workstation


def answers(**reply) -> list[LeftAnswer]:
    return [LeftAnswer("COM3", reply)]


def test_workstation_tells_what_is_staged(cable) -> None:
    now = [Entry(2, False, PATIENT)]
    cable.left.answer("status", answer_status(lambda: now[0]))
    cable.left.keep_connected("auto")
    assert wait_for(cable.right.peers)
    reply = cable.right.ask("status", 1.0)[0].reply
    assert (reply["staged"], reply["open"], reply["pid"]) == (2, False, PATIENT)
    now[0] = Entry(0, True, PATIENT)
    reply = cable.right.ask("status", 1.0)[0].reply
    assert (reply["staged"], reply["open"], reply["pid"]) == (0, True, "")


def test_cannot_tell_is_never_shown_as_nothing_staged() -> None:
    for unknown in ([], [LeftAnswer("COM3", None)], [LeftAnswer("COM3", None, old=True)], answers(status="error"),
                    answers(staged=0, open=False) + [LeftAnswer("COM4", None)]):
        text, warning = left_pc.describe_staged(unknown)
        assert text.startswith("無法確認") and not warning
    assert left_pc.describe_staged(answers(staged=0, open=False)) == ("左機沒有未送出的病灶。", False)
    text, warning = left_pc.describe_staged(answers(staged=2, open=False, pid=PATIENT), "12345")
    assert warning and "2 個" in text and "不同" not in text
    assert "不同" in left_pc.describe_staged(answers(staged=2, open=False, pid="777"), "12345")[0]
    assert left_pc.describe_staged(answers(staged=0, open=True))[1]


class Screening:
    """The BI-RADS 1/2 window of a controller, up to the text that would be written."""

    def __init__(self, ctrl, monkeypatch) -> None:
        state = dict(ok=True, patientId=PATIENT, accessionNo="MG-000001", reportFound=True, existingHash="abc",
                     examDate="2026-12-16", doctorName="",
                     verifiedOrder=dict(pid=PATIENT, acc="MG-000001", exam="2026-12-16", image=""))
        monkeypatch.setattr(mammo_ris_inject, "read_ris_state", lambda **_k: dict(state))
        monkeypatch.setattr(mammo_ris_inject, "read_ris_patient_demographics", lambda: dict(state))
        monkeypatch.setattr("app.main.is_radiologist_allowed", lambda _name: True)
        self.ctrl, self.writes, self.balloons, self.questions = ctrl, [], [], []
        self.replies = {"status": answers(staged=0, open=False), "screen": answers(status="match")}
        self.yes = False
        monkeypatch.setattr(ctrl, "_serial_mgr", SimpleNamespace(
            ask=lambda what, _timeout, **_f: self.replies[what], peers=lambda: [], stop=lambda: None))
        monkeypatch.setattr(ctrl.window, "_claim_ris", lambda *_a: True)
        ctrl.window._claimed_case = ctrl.window._claimed_order = None
        monkeypatch.setattr(ctrl.tray, "showMessage", lambda _title, text, *_a: self.balloons.append(text))
        monkeypatch.setattr(mammo_ris_inject, "inject_mammo_report", lambda text, *_a, **_k: (
            self.writes.append(text), mammo_ris_inject.InjectResult(True))[1])

        def question(_parent, _title, text, *_a):
            self.questions.append(text)
            return ctrl._QMessageBox.StandardButton.Yes if self.yes else ctrl._QMessageBox.StandardButton.No

        monkeypatch.setattr(ctrl._QMessageBox, "question", question)
        ctrl.config["auto_clipboard"] = False
        ctrl._open_benign()
        self.dialog = ctrl._benign_dialog

    def write(self) -> bool:
        return self.ctrl._submit_screening(
            mammo_ris_inject.read_ris_state(), mammo_ris_inject.read_ris_patient_demographics(), "a report")


@pytest.mark.parametrize("staged, said", [
    (answers(staged=2, open=False, pid=PATIENT), "2 個未送出"),
    (answers(staged=0, open=True), "輸入視窗開著"),
    ([], "無法確認"), ([LeftAnswer("COM3", None)], "無法確認"), ([LeftAnswer("COM3", None, old=True)], "無法確認"),
])
def test_findings_on_the_workstation_warn_but_never_hold_up_the_report(
        make_controller, monkeypatch, staged, said) -> None:  # noqa: F811
    """Decision 2: written without a question, whatever the workstation has or does not say."""
    s = Screening(make_controller(), monkeypatch)
    s.replies["status"] = staged
    s.ctrl._look_for_staged(s.dialog, PATIENT)
    assert process_until(lambda: said in s.dialog.left_status.text())
    assert s.write() is True and s.writes == ["a report"] and s.questions == []
    assert said in s.balloons[-1] and "已寫入 RIS" in s.balloons[-1]
    box = s.ctrl._left_box
    assert (box is not None) is not said.startswith("無法")
    if box is not None:
        assert not box.isModal()
        box.close()


def test_nothing_staged_is_said_and_nothing_else_is_shown(make_controller, monkeypatch) -> None:  # noqa: F811
    s = Screening(make_controller(), monkeypatch)
    assert process_until(lambda: "沒有未送出" in s.dialog.left_status.text())
    assert s.write() and s.balloons == ["已寫入 RIS，請確認後自行存檔。"] and s.ctrl._left_box is None


def test_late_answer_from_before_the_window_was_opened_again_is_not_shown(make_controller, monkeypatch) -> None:  # noqa: F811
    s, shows = Screening(make_controller(), monkeypatch), []
    monkeypatch.setattr(s.ctrl, "_ask_left", lambda _what, _timeout, done: shows.append(done))
    s.ctrl._look_for_staged(s.dialog, "other")
    s.ctrl._look_for_staged(s.dialog, PATIENT)
    shows[1](answers(staged=1, open=False, pid=PATIENT))
    shows[0](answers(staged=0, open=False))
    assert "1 個未送出" in s.dialog.left_status.text()


# ---------------------------------------------------------------- F9: whose images are on the screen


def test_only_a_labelled_number_can_contradict() -> None:
    for expected, labelled, others, verdict in (
        (PATIENT, [PATIENT], [], "match"), (PATIENT, [], ["2026", PATIENT], "match"),
        (PATIENT, ["7654321"], [], "mismatch"), (PATIENT, ["7654321"], [PATIENT], "mismatch"),
        (PATIENT, [], ["7654321"], "unsure"), (PATIENT, [], [], "unsure"), ("", [PATIENT], [], "unsure"),
        (PATIENT, ["12345"], [], "unsure"), (PATIENT, [PATIENT, "7654321"], [], "unsure"),
    ):
        assert compare_screen(expected, labelled, others) == verdict


def test_screen_is_not_judged_while_our_own_window_covers_it() -> None:
    in_the_way, said, jobs = [False], [], []
    answer = answer_screen(lambda: ([PATIENT], []), lambda: in_the_way[0], lambda work, _name: jobs.append(work))

    def ask() -> None:
        answer({"pid": PATIENT}, lambda **f: said.append(f["status"]))

    ask()
    ask()  # while the first is being read
    assert said == ["unsure"]
    jobs.pop()()
    assert said == ["unsure", "match"]
    in_the_way[0] = True
    ask()
    jobs.pop()()
    assert said[-1] == "unsure"


def test_unreadable_screen_is_unsure() -> None:
    said = []
    answer_screen(lambda: 1 / 0, lambda: False, lambda work, _name: work())({"pid": PATIENT}, lambda **f: said.append(f))
    assert said == [{"status": "unsure"}]


@pytest.mark.parametrize("yes", [False, True])
def test_another_patient_on_the_workstation_is_asked_about_before_writing(
        make_controller, monkeypatch, yes) -> None:  # noqa: F811
    s = Screening(make_controller(), monkeypatch)
    s.replies["screen"], s.yes = answers(status="mismatch"), yes
    assert s.write() is yes and len(s.writes) == yes and len(s.questions) == 1


@pytest.mark.parametrize("screen", [answers(status="unsure"), [LeftAnswer("COM3", None)], []])
def test_unsure_screen_does_not_interrupt_and_is_not_called_a_match(
        make_controller, monkeypatch, screen) -> None:  # noqa: F811
    s = Screening(make_controller(), monkeypatch)
    s.replies["screen"] = screen
    assert s.write() and not s.questions and "未能核對" in s.balloons[-1]
    assert left_pc.screen_verdict(screen) == "unsure"


def test_main_form_asks_only_about_another_patient(make_controller, monkeypatch) -> None:  # noqa: F811
    from PySide6.QtWidgets import QMessageBox

    window, asked = make_controller().window, []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **_k: asked.append(a[2]) or QMessageBox.StandardButton.No)
    for status, allowed in (("match", True), ("unsure", True), ("mismatch", False)):
        question = SimpleNamespace(wait=lambda _s, status=status: answers(status=status))
        assert window._write_despite_screen(question) is allowed
    assert len(asked) == 1 and window.ask_screen is not None


# ---------------------------------------------------------------- F3: how a search ended


def test_result_is_reported_until_the_right_pc_has_heard_it() -> None:
    now, asked, there = [0.0], [], [True]
    heard = iter([None, None, {"status": "ok"}])

    def ask(what, _timeout, **fields):
        asked.append((what, fields))
        return next(heard)

    reporter = ResultReporter(ask, lambda what: what == "result" and there[0],
                              spawn=lambda work, _name: work(), clock=lambda: now[0])
    reporter.report("r1", "opened")
    there[0] = False
    assert reporter.retry() and len(asked) == 1  # unplugged: kept, and no thread meanwhile
    there[0] = True
    while reporter.retry():
        pass
    assert asked == [("result", {"id": "r1", "status": "opened", "check": False})] * 3
    there[0] = False  # no right PC, or an older one
    reporter.report("r2", "failed", True)
    assert reporter.retry()
    now[0] += 121
    assert not reporter.retry() and len(asked) == 3  # given up after a while


def sent_search(*statuses: str, first="1") -> tuple[Station, str]:
    s = Station(*statuses)
    s.run()
    s.row = row(first)
    assert s.run() >= 1
    return s, request_id_of(s.post.packets[-1])


@pytest.mark.parametrize("status, said, problem", [
    ("opened", "核對相符", False), ("found", "未自動開片", False), ("failed", "未能開片", True), ("expired", "逾時", True),
])
def test_right_pc_shows_the_result_of_the_open_order(status, said, problem) -> None:
    s, rid = sent_search()
    s.service._stop = threading.Event()  # running
    s.service.note_result(rid, status, False)
    s.service.note_result(rid, status, False)  # said again
    s.run()
    assert said in s.said[-1][0] and s.said[-1][1] is problem and s.service.warnings == ()


def test_images_that_were_not_verified_warn_on_the_right_pc_too() -> None:
    s, rid = sent_search()
    s.post.cancel_answer = "finished"
    s.row = row("2")
    s.run()
    for _ in range(2):
        s.service.note_result(rid, "failed", True)  # late: RIS shows the next order
    assert len(s.service.warnings) == 1 and "人工確認" in s.service.warnings[0]
    s.service.note_result(new_request().request_id, "failed", True)  # not one of ours that is remembered
    assert len(s.service.warnings) == 1


def test_result_of_an_earlier_order_does_not_change_the_status() -> None:
    s, rid = sent_search()
    s.post.cancel_answer = "cancelled"
    s.service._stop = threading.Event()
    s.row = row("2")
    s.run()
    before = list(s.said)
    s.service.note_result(rid, "superseded", False)
    s.run()
    assert s.said == before


def test_workstation_reports_each_search_without_patient_data(rig, qapp) -> None:  # noqa: F811
    r = rig()
    r.link.replies = {"result": {"status": "ok"}}
    r.auto.set_enabled(True)
    text = packet()
    assert r.link.handle(text) == "accepted"
    r.settle(qapp)
    assert process_until(lambda: any(what == "result" for what, _ in r.link.asked))
    sent = next(fields for what, fields in r.link.asked if what == "result")
    assert sent == {"id": request_id_of(text), "status": "opened", "check": False}


# ---------------------------------------------------------------- F4: asked right before opening


@pytest.mark.parametrize("answer, opens", [
    (None, True), ({"status": "unknown"}, True), ({"status": "same"}, True), ({"status": "unsupported"}, True),
    ({"status": "error"}, True), ({}, True), ({"status": "left"}, False),
])
def test_only_the_express_word_that_ris_has_left_keeps_images_closed(rig, qapp, answer, opens) -> None:  # noqa: F811
    """Decision 1: without an answer it opens the images as before."""
    r = rig()
    r.link.replies = {"open": answer} if answer is not None else {}
    r.auto.set_enabled(True)
    text = packet()
    r.link.handle(text)
    r.settle(qapp)
    assert [what for what, _ in r.link.asked].count("open") == 1
    assert r.link.asked[0] == ("open", {"id": request_id_of(text)})
    if opens:
        assert "相符" in r.status
    else:
        assert "已不是同一筆" in r.status
        assert r.auto.receiver.enabled and r.auto.receiver.cancel(request_id_of(text)) == "cancelled"


def test_search_that_only_looks_does_not_ask(rig, qapp) -> None:  # noqa: F811
    r = rig(auto_open_images=False)
    r.auto.set_enabled(True)
    r.link.handle(packet())
    r.settle(qapp)
    assert not any(what == "open" for what, _ in getattr(r.link, "asked", []))


def test_question_comes_before_the_mouse_is_moved_to_the_patient() -> None:
    desk, moves = FakeSecurView(), []
    move = desk.move
    desk.move = lambda point: moves.append(point) or move(point)
    outcome = LocalSearch(desk, LineReader(PATIENT, "0012346", "2026-12-17")).run(
        calibration(), SearchRequest.create(PATIENT, "123456789001", "2026-12-17"),
        ris_has_left=lambda: moves.append("asked") or True)
    assert outcome.status == "superseded" and not outcome.double_clicked and outcome.safe_to_continue
    assert moves[-1] == "asked"  # nothing was pointed at afterwards


def test_silent_right_pc_costs_a_moment_only(cable) -> None:
    cable.right._answers["open"] = lambda _msg, _reply: None  # never answers
    cable.left.keep_connected("auto")
    assert wait_for(lambda: cable.left.peer is not None)
    started = time.monotonic()
    assert cable.left.ask("open", 0.3, id="x") is None and time.monotonic() - started < 0.6
    cable.left.close()
    assert wait_for(lambda: cable.left._channel is None)
    assert cable.left.ask("open", 0.3, id="x") is None


def test_right_pc_answers_from_what_ris_showed_last() -> None:
    s, rid = sent_search()
    assert s.service.check_open(rid) == "unknown"  # not running
    s.service._stop = threading.Event()
    assert s.service.check_open(rid) == "same"
    assert s.service.check_open(new_request().request_id) == "unknown"
    s.row = row("1", rowMatchesVisible=False)  # RIS is changing orders
    s.service.poll()
    assert s.service.check_open(rid) == "unknown"
    s.row = None  # RIS does not answer
    s.service.poll()
    assert s.service.check_open(rid) == "unknown"
    s.row = row("1")
    s.run()
    assert s.service.check_open(rid) == "same"
    s.now += 10  # nobody has read RIS since
    assert s.service.check_open(rid) == "unknown"
    s.row = row("2", "777")
    s.run()
    assert s.service.check_open(rid) == "left"
    s.row = NOTHING
    s.run()
    assert s.service.check_open(rid) == "left"


def test_another_accession_of_the_same_patient_and_day_is_the_same_images() -> None:
    s, rid = sent_search()
    s.service._stop = threading.Event()
    order = s.post.requester.order_of(rid)
    from dataclasses import replace

    s.service._shown = (replace(order, accession=order.accession + "001"), s.now)
    assert s.service.check_open(rid) == "same"
    s.service._shown = (replace(order, study_date="2020-01-01"), s.now)
    assert s.service.check_open(rid) == "left"


# ---------------------------------------------------------------- F5: both sides know the current order


def receiver(store, bench=None) -> SearchReceiver:
    return SearchReceiver(lambda *_a: SearchOutcome("opened", "ok"), lambda _e: None, read_clipboard=lambda: "",
                          read_sequence=lambda: 1, spawn=lambda _work: None, order=store)


def test_older_order_is_still_refused_after_the_workstation_was_restarted(tmp_path) -> None:
    path = tmp_path / "MammoSoon" / "search-order.json"
    store = SearchOrderStore(path, spawn=lambda work: work())
    first, second = new_request("1"), new_request("2")
    r = receiver(store)
    r.start()
    assert r.submit(encode_request(second)) == "accepted"

    again = receiver(SearchOrderStore(path))
    again.start()
    assert again.submit(encode_request(first)) == "stale"
    assert again.submit(encode_request(new_request("3"))) == "accepted"
    # Without the file it would have been taken
    fresh = receiver(None)
    fresh.start()
    assert fresh.submit(encode_request(first)) == "accepted"

    text = path.read_text(encoding="utf-8")
    assert PATIENT not in text and "2026-12-17" not in text and set(json.loads(text)) == {"version", "ticks", "numbers"}


@pytest.mark.parametrize("content", ["", "{", "[]", '{"version":1,"ticks":"5","numbers":[]}',
                                     '{"version":1,"ticks":5,"numbers":[["0012345",1]]}', '{"version":9}'])
def test_damaged_order_file_is_as_good_as_none(tmp_path, content) -> None:
    path = tmp_path / "order.json"
    path.write_text(content, encoding="utf-8")
    assert SearchOrderStore(path).load() == NewestSearch()


def test_saving_the_order_never_waits_and_keeps_the_latest(tmp_path) -> None:
    jobs, store = [], None
    store = SearchOrderStore(tmp_path / "o.json", spawn=jobs.append)
    for ticks in (1, 2, 3):
        store.save(NewestSearch(ticks, (("a" * 12, ticks),)))
    assert len(jobs) == 1 and not (tmp_path / "o.json").exists()
    jobs.pop()()
    assert store.load() == NewestSearch(3, (("a" * 12, 3),))


def test_restarted_right_pc_with_a_slower_clock_is_believed_when_com_says_who_it_is() -> None:
    bench, now = Bench(), search_packet.utc_ticks()
    assert bench.receiver.submit(encode_request(new_request("1"), now)) == "accepted"
    sender = "ab" * 6
    later = SearchRequest(f"{sender}80008{1:015x}", PATIENT, "2", "2026-12-17")
    slower = encode_request(later, now - 30 * 10_000_000)
    assert bench.receiver.submit(slower) == "stale"  # by its stamp alone it is older
    bench.receiver.note_order(sender, 0, [])
    assert bench.receiver.submit(slower) == "accepted"
    # And the one before it is not wanted any more
    assert bench.receiver.submit(encode_request(new_request("3"))) == "stale"


def test_lost_cancel_is_made_up_for_by_the_next_heartbeat() -> None:
    bench, seen = Bench(), []
    request = new_request()
    origin = origin_of(request.request_id)

    def during(control) -> None:
        bench.receiver.note_order(origin.sender, origin.number, [request.request_id])
        seen.append(control())
        bench.receiver.note_order(origin.sender, origin.number - 1, [])  # older than this search
        bench.receiver.note_order("ef" * 6, 10_000, [])  # another right PC knows nothing about it
        seen.append(control())
        bench.receiver.note_order(origin.sender, origin.number, [])
        seen.append(control())

    # "ef…" is another program, so the order of this one has to be said again
    bench.during = during
    bench.receiver.submit(encode_request(request))
    bench.work()
    assert seen == [False, False, True]
    assert bench.receiver.cancel(request.request_id) == "cancelled"


def test_heartbeat_carries_the_wanted_searches_of_the_right_pc() -> None:
    post = Post("accepted")
    c = Cable()
    try:
        c.right._order_state = lambda: post.requester.order_state
        heard = []
        c.left.on_right_order = lambda *a: heard.append(a)
        c.left.keep_connected("auto")
        post.requester.request(confirm_row(row("1")))
        first = post.requester.order_state["wanted"]
        assert wait_for(lambda: heard and heard[-1][2] == first and len(first) == 1)
        post.requester.step(0.0)
        assert post.requester.order_state["wanted"] == first  # delivered, and still wanted
        post.requester.request(confirm_row(row("2")))
        second = post.requester.order_state
        assert len(second["wanted"]) == 1 and second["wanted"] != first
        assert second["upto"] == origin_of(second["wanted"][0]).number
        post.requester.cancel(1.0)
        assert post.requester.order_state == {**second, "wanted": []}
        assert wait_for(lambda: heard[-1] == (search_packet.this_sender(), second["upto"], []))
    finally:
        c.close()


def test_request_is_not_wanted_any_more_before_its_cancel_is_sent() -> None:
    post = Post("accepted")
    seen = []
    post.requester._cancel_com = lambda *_a: seen.append(post.requester.order_state["wanted"]) or "cancelled"
    post.requester.request(confirm_row(row("1")))
    post.requester.step(0.0)
    post.requester.request(confirm_row(row("2")))
    post.requester.step(1.0)
    post.requester.cancel(2.0)
    assert seen == [[], []]


# ---------------------------------------------------------------- F7: why the workstation takes nothing


@pytest.mark.parametrize("status, said", [("disabled", "未開啟"), ("paused", "校正"), ("invalid", "時間")])
def test_refusing_workstation_is_not_sent_the_clipboard(status, said) -> None:
    post = Post(status, status, "accepted")
    post.requester.request(confirm_row(row()))
    for now in (0.0, 1.0):
        delivery = post.requester.step(now)
        assert delivery.status == "waiting" and said in delivery.reason
    assert not post.clip.writes and post.requester.step(2.0).status == "com"
    assert len({request_id_of(p) for p in post.packets}) == 1


def test_com_switched_off_here_still_uses_the_clipboard() -> None:
    from app.image_request import no_com

    post = Post()
    post.requester._send_com = no_com
    post.requester.request(confirm_row(row()))
    assert post.requester.step(0.0).status == "clipboard"


def test_reason_is_a_notification_once_and_not_for_every_patient() -> None:
    s = Station("disabled")
    s.run()
    for patient in "123":
        s.row = row(patient)
        s.run(20.0)
    failed = [problem for text, problem in s.said if "未能通知" in text]
    assert failed == [True, False, False]


def test_unanswered_cancel_is_repeated_and_the_warning_updated() -> None:
    s, rid = sent_search()
    s.row = row("2")
    s.run(1.0)
    assert len(s.service.warnings) == 1 and "未確認取消" in s.service.warnings[0]
    s.post.cancel_answer = "cancelled"
    s.run(8.0)
    assert s.post.cancelled[0] == rid and s.post.cancelled.count(rid) >= 2
    assert s.service.warnings == ("已確認：左機沒有開啟上一筆影像",)
    asked = len(s.post.cancelled)
    s.run(30.0)
    assert len(s.post.cancelled) == asked


@pytest.mark.parametrize("answer, said", [("opening", "已開始開啟"), ("finished", "可能已開啟")])
def test_late_answer_may_also_confirm_the_worse(answer, said) -> None:
    s, _ = sent_search()
    s.row = row("2")
    s.run(1.0)
    s.post.cancel_answer = answer
    s.run(8.0)
    assert len(s.service.warnings) == 1 and said in s.service.warnings[0]


def test_warning_for_a_request_from_the_clipboard_stays_as_it_is() -> None:
    s, rid = sent_search("no_listener")
    s.row = row("2")
    s.run(1.0)
    s.post.cancel_answer = "cancelled"
    s.run(10.0)
    assert s.post.cancelled.count(rid) == 1 and "未確認取消" in s.service.warnings[0]


# ---------------------------------------------------------------- F8 and F12: the case in RIS


def demo(**changes) -> dict:
    return {"ok": True, "demographicsComplete": True, "patientId": PATIENT, "examDate": "2026-12-17",
            "accessionNo": "MG1", "orderAccession": "MG1", **changes}


def test_early_check_compares_chart_number_and_date_only() -> None:
    assert compare_case(demo(), "12345", "2026/12/17")["status"] == "match"
    assert compare_case(demo(), PATIENT, "")["status"] == "match"
    assert compare_case(demo(accessionNo="another", orderAccession="another"), PATIENT, "2026-12-17")["status"] == "match"
    other = compare_case(demo(), "777", "2026-12-17")
    assert (other["status"], other["samePid"]) == ("mismatch", False)
    day = compare_case(demo(), PATIENT, "2026-12-16")
    assert (day["status"], day["samePid"], day["sameDate"]) == ("mismatch", True, False)
    for unclear in (demo(ok=False), demo(patientId=""), demo(demographicsComplete=False)):
        assert compare_case(unclear, "777", "") == {"status": "unknown"}


LONG = "全乳切除 右　" + "備註" * 400
FOUND = prior_comparison.Lookup(
    "已帶入助理備稿（第 1 版）", "> block", LONG, mastectomy=("R",), case_key="k", draft_revision=1, state="found",
    rows=(("2024/05/06", "BI-RADS category 2"),), ready=True)


def ask_case(case: CaseAnswers):
    """`ask` of the workstation, straight to the right PC's answers."""

    def ask(what, _timeout, **fields):
        said = []
        getattr(case, what)(json.loads(json.dumps(fields)), lambda **f: said.append(f))
        assert all(len(encode_frame(f).encode()) < 1200 for f in said)
        return json.loads(json.dumps(said[0]))

    return ask


def test_draft_comes_in_parts_for_the_patient_and_day_in_ris(qapp) -> None:
    ris = demo()
    case = CaseAnswers(lambda: ris, lambda *_a, **_k: FOUND, lambda work: work())
    check_, views = RisCheck(ask_case(case)), []
    check_.changed.connect(views.append)
    check_.look(PATIENT, "2026-12-17")
    assert process_until(lambda: check_.view.draft)
    assert check_.view.draft == draft_summary(FOUND) and len(check_.view.draft) > 2 * PART_LENGTH
    assert "2024/05/06 BI-RADS category 2" in check_.view.draft and not check_.view.problem
    assert check_.view.side_problem("Rt") and not check_.view.side_problem("Lt")

    check_.look("777", "2026-12-17")  # another patient: gone at once, before anybody has answered
    assert check_.view == RisView()
    assert process_until(lambda: check_.view.problem)
    assert PATIENT in check_.view.problem and not check_.view.draft
    check_.look(PATIENT, "2026-12-16")
    assert process_until(lambda: "檢查日期" in check_.view.problem) and not check_.view.draft


def test_draft_is_not_shown_without_a_day_or_when_ris_has_moved_on(qapp) -> None:
    looked_up, readings = [], []

    def read():
        readings.append(1)
        return demo() if len(readings) == 1 else demo(patientId="777")

    case = CaseAnswers(read, lambda *a, **_k: looked_up.append(a) or FOUND, lambda work: work())
    check_ = RisCheck(ask_case(case))
    check_.look(PATIENT, "2026-12-17")
    assert process_until(lambda: len(readings) == 2)
    process_until(lambda: False, 0.1)
    assert not looked_up and check_.view == RisView()
    assert case._find_draft(PATIENT, "") == {"status": "unknown"}


def test_late_answer_about_the_last_patient_is_dropped(qapp) -> None:
    go = threading.Event()

    def ask(_what, _timeout, **fields):
        if fields["pid"] == "777":
            go.wait(3)
            return {"status": "mismatch", "samePid": False, "pid": PATIENT}
        return None

    check_ = RisCheck(ask)
    check_.look("777", "")
    process_until(lambda: False, 0.05)
    check_.look(PATIENT, "")
    go.set()
    process_until(lambda: False, 0.1)
    assert check_.view == RisView()


def test_popup_warns_early_and_never_fills_in_the_draft(qapp, monkeypatch) -> None:
    from workstation.config import load_config
    from workstation.ocr_engine import CaptureResult
    from workstation.ui_popup import PopupWindow

    ris = demo()
    link = SimpleNamespace(knows=lambda _what: True, ask=ask_case(CaseAnswers(lambda: ris, lambda *_a, **_k: FOUND, lambda work: work())))
    monkeypatch.setattr("workstation.ui_popup.grab_monitor_at", lambda *_a: None)
    monkeypatch.setattr(PopupWindow, "_ocr_worker", lambda *_a: None)
    popup = PopupWindow(lambda: load_config(), lambda: None, serial_sender=link)

    def capture(pid: str) -> None:
        popup.hide()
        popup.trigger_at_cursor(10, 10)
        assert popup._draft_lbl.isHidden() and popup._ris_banner.isHidden()  # before anything is recognised
        popup._apply_capture_result(popup._capture_seq, CaptureResult(
            side="Rt", side_source="R-CC", study_date="2026-12-17", pid_candidates=[pid]))

    try:
        capture(PATIENT)
        assert process_until(lambda: "2024/05/06" in popup._draft_lbl.text())
        assert not popup._draft_banner.isHidden()  # Rt is the side that was removed
        popup._flip_side()
        assert popup._draft_banner.isHidden()
        assert not popup._queue and not popup._dist_field.text() and not popup._size_field.text()
        popup._pid_field.setText("777")
        popup._on_pid_edited()
        assert popup._draft_lbl.isHidden()
        assert process_until(lambda: not popup._ris_banner.isHidden())
        capture(PATIENT)
        assert popup.entry == Entry(0, True, "")
    finally:
        popup.hide()
        popup.deleteLater()


# ---------------------------------------------------------------- F13: stop at once


def test_right_pc_can_stop_the_workstation_but_not_start_it(rig, qapp) -> None:  # noqa: F811
    r = rig()
    said = []
    r.auto.set_enabled(True)
    r.link.answers["stop"]({}, lambda **f: said.append(f["status"]))
    assert said == ["stopped"] and not r.auto.receiver.enabled  # at once, before the menu follows
    assert r.auto.receiver.submit(packet()) == "disabled"
    assert process_until(lambda: not r.auto._act_enable.isChecked())
    assert r.config["auto_retrieval"] is False and r.config["auto_open_images"] is True and r.link.handle is None
    r.link.answers["stop"]({}, lambda **f: said.append(f["status"]))
    assert said[-1] == "off" and set(r.link.answers) == {"stop"}  # nothing to switch it on with
    r.auto.set_enabled(True)
    process_until(lambda: False, 0.05)
    assert r.auto.receiver.enabled


def test_stop_says_when_the_images_are_already_being_opened() -> None:
    bench, said = Bench(), []

    def during(control) -> None:
        control.begin_opening()
        said.append(bench.receiver.halt())

    bench.during = during
    bench.receiver.submit(encode_request(new_request()))
    bench.work()
    assert said == ["opening"] and not bench.receiver.enabled
    assert left_pc.describe_stop(answers(status="opening")) == (
        "左機已關閉接收，但當時已開始開啟影像。請核對左機目前的病人。", True)
    for unknown in ([], [LeftAnswer("COM3", None)], [LeftAnswer("COM3", None, old=True)], answers(status="error")):
        text, look = left_pc.describe_stop(unknown)
        assert look and text.startswith("無法確認")


def test_stop_from_the_tray_of_the_right_pc(make_controller, monkeypatch) -> None:  # noqa: F811
    ctrl, asked, balloons = make_controller(), [], []
    ctrl._serial_mgr.ask = lambda what, _t, **_f: asked.append(what) or answers(status="stopped")
    monkeypatch.setattr(ctrl.tray, "showMessage", lambda _title, text, *_a: balloons.append(text))
    ctrl._stop_left()
    assert process_until(lambda: balloons) and asked == ["stop"] and "已停止" in balloons[0]
    assert ctrl._left_box is None


# ---------------------------------------------------------------- F14: the hotkey on the workstation


def test_workstation_can_only_open_the_report_window(make_controller, monkeypatch) -> None:  # noqa: F811
    from app import main as rp_main

    opened, wrote, said = [], [], []
    monkeypatch.setattr(rp_main.RightPcController, "_open_benign", lambda _self: opened.append(threading.current_thread()))
    monkeypatch.setattr(mammo_ris_inject, "inject_mammo_report", lambda *_a, **_k: wrote.append(1))
    ctrl = make_controller()
    questions = ctrl._com_answers()
    assert set(questions) == {"open", "result", "case", "draft", "window"}
    threading.Thread(target=lambda: questions["window"]({}, lambda **f: said.append(f["status"]))).start()
    assert process_until(lambda: opened) and said == ["ok"] and not wrote
    assert opened[0] is threading.main_thread()
    ctrl._closing = True
    questions["window"]({}, lambda **f: said.append(f["status"]))
    ctrl._closing = False
    process_until(lambda: False, 0.05)
    assert said[-1] == "closing" and len(opened) == 1


# ---------------------------------------------------------------- F10: quality of the line


def test_diagnosis_has_ids_and_codes_but_no_patient_data(cable, tmp_path) -> None:
    from test_search_link import REPORT

    cable.listen(lambda _packet: "accepted")
    request = new_request()
    cable.right.send_search(encode_request(request))
    assert cable.left.send_payload(REPORT).ok
    assert wait_for(lambda: cable.left.stats.skew_s is not None)
    paths = [
        link_health.write_diagnostics(tmp_path, "left", __version__, {"COM5": cable.left.stats.snapshot()}),
        link_health.write_diagnostics(
            tmp_path, "right", __version__, {p: s.snapshot() for p, s in cable.right.stats().items()}),
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert request.request_id in text and '"accepted"' in text and '"applied"' in text
        for private in (PATIENT, request.accession, "2026-12-17", "2026-12-15", "MAMMO_"):
            assert private not in text
    left = json.loads(paths[0].read_text(encoding="utf-8"))["ports"]["COM5"]
    assert left["roundTripMs"]["count"] >= 1 and abs(left["clockDifferenceSeconds"]) < 2


def test_log_leaves_out_whatever_is_not_an_id_or_a_code_word() -> None:
    stats = LinkStats()
    stats.event("search", PATIENT, "右機 RIS 病歷號 0012345")
    stats.event("search", "123456789001", PATIENT)
    assert [set(e) for e in stats.snapshot()["events"]] == [{"at", "event"}] * 2


def test_clock_difference_is_told_to_both_and_only_reminded_of(cable, monkeypatch) -> None:
    from workstation import serial_link

    real = search_packet.utc_ticks
    monkeypatch.setattr(serial_link, "utc_ticks", lambda: real() + (
        0 if threading.current_thread().name.startswith("MammoSerial") else 300 * 10_000_000))
    cable.left.keep_connected("auto")
    assert wait_for(lambda: cable.right.peers() and cable.right.peers()[0].skew_s is not None)
    assert abs(cable.right.peers()[0].skew_s - 300) < 3 and "5 分鐘" in link_health.skew_reminder(300.0)
    assert link_health.skew_reminder(119.0) == link_health.skew_reminder(None) == ""


# ---------------------------------------------------------------- the whole workstation program


@pytest.fixture
def workstation_app(qapp, monkeypatch, tmp_path):
    from workstation import config as ws_config
    from workstation import main as ws_main

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ws_config, "get_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("PySide6.QtWidgets.QApplication", lambda *_a: qapp)
    monkeypatch.setattr(ws_main, "set_dpi_aware", lambda: None)
    monkeypatch.setattr(ws_main.WorkstationApp, "_bind_listeners", lambda self: None)
    monkeypatch.setattr(ws_main.WorkstationApp, "_prewarm_ocr", lambda self: None)
    monkeypatch.setattr(qapp, "quit", lambda: None, raising=False)
    app = ws_main.WorkstationApp()
    yield app
    app._shutdown()
    app.popup.close()


def test_program_stays_connected_but_takes_searches_only_when_switched_on(workstation_app) -> None:
    """Decision 4, with all settings at their defaults."""
    app = workstation_app
    link = app.com_link
    assert (app.config["auto_retrieval"], app.config["auto_open_images"], app.config["report_hotkey"]) == (
        False, False, "")
    assert link._keeper is not None and link._listener is None and not app.auto_retrieval.receiver.enabled
    assert set(link._answers) == {"status", "screen", "stop"}
    app._on_config_saved({**app.config, "transport": "clipboard"})
    assert link._keeper is None and "剪貼簿" in app.com_menu._act_peer.text() or link._keeper is None
    app._on_config_saved({**app.config, "transport": "serial", "serial_port": "COM7"})
    assert link._keeper.port_setting == "COM7" and link._listener is None
    app.popup._queue.append({"type": "arch", "side": "Rt"})
    app._poll_events()
    assert app._entry.staged == 1
    app.popup._clear_queue()
    path = app.com_menu.export()
    assert path is not None and re.fullmatch(r"com-diagnostics-left-\d{8}-\d{6}\.json", path.name)


def test_defaults_that_open_or_receive_are_still_off() -> None:
    from app.config import DEFAULT_CONFIG as RIGHT
    from workstation.config import DEFAULT_CONFIG as LEFT

    assert LEFT["auto_retrieval"] is LEFT["auto_open_images"] is RIGHT["auto_retrieval"] is False
    assert RIGHT.get("ris_auto_stage", False) is False
