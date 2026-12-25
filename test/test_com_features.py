"""What the two programs tell each other over the COM line besides findings and searches.

Four rules hold throughout: no answer over COM never keeps images from being opened, findings left on the
workstation only bring a warning, an older workstation is still sent searches, and an open port does not mean
that searches are taken.
"""

from __future__ import annotations

import gc
import json
import os
import queue
import re
import threading
import time
from types import SimpleNamespace

import pytest
from fake_securview import FakeSecurView, LineReader, calibration
from PySide6.QtWidgets import QApplication
from test_auto_retrieval import packet, rig  # noqa: F401  (a fixture)
from test_image_request import NOTHING, Post, Station, make_controller, row  # noqa: F401
from test_search_link import Bench, Cable, Clip, FakePort, new_request, wait_for
from test_serial_link import MockSerialBus

from app import left_pc
from app.com_answers import PART_LENGTH, CaseAnswers, compare_case, draft_summary
from app.ris_orders import confirm_row
from bridge import mammo_ris_inject, prior_comparison
from workstation import __version__, auto_retrieval, link_health, search_packet, serial_link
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


def greet(*channels: SerialChannel) -> None:
    """Each hears the other's ping or pong."""
    for channel, other in zip(channels, reversed(channels)):
        channel.note_peer(Peer(__version__, frozenset({"crc"}), "ready", other.stream))


def test_lost_line_is_repeated_but_nothing_is_taken_twice() -> None:
    ours, theirs = SerialChannel("A", Wire()), SerialChannel("B", Wire())
    greet(ours, theirs)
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
        ours.accept(add_check(encode_frame({"type": "nack", "after": "", "from": theirs.stream})))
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


PAYLOAD = {"type": "payload", "id": "1", "payload": "old findings"}
COMMANDS = [PAYLOAD, {"type": "search", "id": "1"}, {"type": "search_cancel", "id": "1"},
            {"type": "ask", "what": "window", "n": 1}, {"type": "ask", "what": "stop", "n": 1}]


def nack(asker: SerialChannel, after: str = ".0") -> str:
    return add_check(encode_frame({"type": "nack", "after": after, "from": asker.stream}))


@pytest.mark.parametrize("told_first", [True, False])
@pytest.mark.parametrize("frame", COMMANDS)
def test_program_started_again_is_not_sent_what_the_last_one_was(frame, told_first) -> None:
    """C05: only one end has opened its port anew. It does not know what was done before."""
    ours, before, after = (SerialChannel(name, Wire()) for name in "ABB")
    greet(ours, before)
    ours.send(frame)
    if told_first:
        greet(ours, after)
    for place in (".0", f"{ours.stream}.0"):
        ours.accept(nack(after, place))
    if not told_first:
        greet(ours, after)
        ours.accept(nack(after))
    ours.accept(nack(before))  # nor is one of the old program's still on its way
    assert len(ours._ser.lines) == 1
    # What is sent to the new one is repeated as ever, also the very first line
    ours.send({"type": "search", "id": "2"})
    ours.accept(nack(after))
    assert ours._ser.lines[1:] == [ours._ser.lines[1]] * 2 and '"2"' in ours._ser.lines[1]


def test_side_that_does_not_name_its_stream_is_checked_but_gets_nothing_twice() -> None:
    ours = SerialChannel("A", Wire())
    ours.note_peer(Peer("1.4.23", frozenset({"crc"})))
    ours.send(PAYLOAD)
    ours.accept(add_check(encode_frame({"type": "nack", "after": ".0"})))
    assert len(ours._ser.lines) == 1 and check(ours._ser.lines[0]) is True


def test_line_that_was_not_written_whole_is_never_repeated() -> None:
    class Failing(Wire):
        def write_line(self, text: str) -> None:
            if "old findings" in text:
                self.lines.append(text[:20])
                raise OSError("Serial write timed out")
            super().write_line(text)

    ours, theirs = SerialChannel("A", Failing()), SerialChannel("B", Wire())
    greet(ours, theirs)
    with pytest.raises(OSError):
        ours.send(PAYLOAD)
    ours.accept(nack(theirs))
    assert ours._ser.lines == [ours._ser.lines[0]] and not ours.is_open
    with pytest.raises(OSError):  # nothing follows the fragment
        ours.send({"type": "search", "id": "2"})


def test_line_nobody_waits_for_any_more_is_not_repeated() -> None:
    """After "unknown" to what became of findings, other ones may be sent. The first must not follow then."""
    ours, theirs = SerialChannel("A", Wire()), SerialChannel("B", Wire())
    greet(ours, theirs)
    assert ours.request(PAYLOAD, lambda _m: False, 0.01) is None
    ours.accept(nack(theirs))
    assert len(ours._ser.lines) == 1


def report(size: str) -> str:
    from workstation.schema import encode_payload

    return encode_payload([{"type": "mass", "side": "Rt", "size": size}], pid_candidates=[PATIENT])


class Broken:
    """The first line with findings is cut off, and the driver reports an error."""

    def __init__(self, factory) -> None:
        self._factory, self.cut = factory, []

    def __call__(self, port, baudrate=115200):
        real = self._factory(port, baudrate)
        write = real.write_line

        def write_line(text: str) -> None:
            if '"type":"payload"' in text and not self.cut:
                self.cut.append(text)
                write(text[: len(text) // 2])
                raise OSError("Serial write timed out")
            write(text)

        real.write_line = write_line
        return real


@pytest.mark.parametrize("kept", [True, False])
def test_findings_said_not_to_be_sent_do_not_turn_up_beside_the_corrected_ones(cable, kept) -> None:
    """C05 and F6: "offline" stays certain. Whatever the other side asks for again, the first never arrive."""
    broken = cable.left._port_factory = Broken(cable.left._port_factory)
    if kept:
        cable.left.keep_connected("auto")
        assert wait_for(lambda: cable.left.peer is not None)
    first, corrected = report("1.2"), report("2.1")
    result = cable.left.send_payload(first)
    assert (result.status, result.fallback_needed) == ("offline", True) and broken.cut
    assert wait_for(lambda: cable.left.send_payload(corrected).ok)
    rp = cable.right._open_ports["COM6"]
    rp.channel.accept("garbage")  # one more damaged line: asks for all it may have missed
    time.sleep(0.2)
    assert cable.reports == [corrected]


def test_right_pc_started_again_does_not_get_the_last_findings_once_more(cable) -> None:
    cable.left.keep_connected("auto")
    assert wait_for(lambda: cable.left.peer is not None)
    channel, first = cable.left._channel, report("1.2")
    assert cable.left.send_payload(first).ok
    cable.right.stop()
    again, got = SerialReceiverManager(
        lambda _p, raw: got.append(raw) or {"status": "applied"}, port_factory=cable.bus.make_factory("right"),
        port_lister=lambda: cable.bus.listed_ports("right"), scan_interval_s=0.05), []
    again.start()
    try:
        assert wait_for(again.peers)
        for _ in range(3):
            again._open_ports["COM6"].channel.accept("garbage")
        time.sleep(0.2)
        assert cable.left._channel is channel and got == []  # its end of the cable was open all the time
        assert cable.left.send_payload(report("2.1")).ok and len(got) == 1
    finally:
        again.stop()


def introduce(*channels: SerialChannel) -> None:
    """As greet(), for versions that say whom a line is for."""
    for channel, other in zip(channels, reversed(channels)):
        channel.note_peer(Peer(__version__, frozenset({"crc", "to"}), "ready", other.stream))


@pytest.mark.parametrize("frame", COMMANDS)
def test_nack_held_up_until_the_other_side_was_started_again_brings_it_nothing_old(frame) -> None:
    """R2-03: the "nack" is from the stream the sender still believes in, and the new program has not said a
    word yet, so only the new program itself can tell that the line is not for it."""
    ours, before, after = (SerialChannel(name, Wire()) for name in "ABB")
    introduce(ours, before)
    ours.send(frame)
    ours.accept(nack(before))
    first, again = ours._ser.lines
    assert first == again and json.loads(again)["to"] == before.stream and check(again) is True
    assert check(again.replace(before.stream, after.stream)) is False  # covered by the check value
    assert after.accept(again) is None and after.stats["misaddressed_lines"] == 1
    # In the same generation it is repeated and taken as ever, once
    assert before.accept(again)["type"] == frame["type"] and before.accept(again) is None
    # Nor later, when the two know each other, and what is new arrives
    introduce(ours, after)
    assert after.accept(again) is None
    ours.accept(nack(before))
    ours.send({**frame, "id": "new"})
    ours.accept(nack(after))
    assert [m and m["id"] for m in map(after.accept, ours._ser.lines[2:])] == ["new", None]


def test_version_without_addresses_still_gets_and_sends_lines() -> None:
    ours, theirs = SerialChannel("A", Wire()), SerialChannel("B", Wire())
    ours.note_peer(Peer(__version__, frozenset({"crc"}), "", theirs.stream))
    ours.send(PAYLOAD)
    assert "to" not in json.loads(ours._ser.lines[0])
    greet(theirs, ours)
    assert theirs.accept(ours._ser.lines[0])["id"] == "1"
    # But one that gives them has done so in every line since it knows us
    theirs.note_peer(Peer(__version__, frozenset({"crc", "to"}), "", ours.stream))
    ours.send({**PAYLOAD, "id": "2"})
    assert theirs.accept(ours._ser.lines[1]) is None


class Feed(Wire):
    """A port with these lines waiting on it, then it is unplugged."""

    def __init__(self, *lines: str) -> None:
        super().__init__()
        self.waiting = list(lines)

    def read_line(self, _timeout: float = 0.25) -> str:
        if not self.waiting:
            raise OSError("unplugged")
        return self.waiting.pop(0)


def test_restarted_programs_do_nothing_that_was_meant_for_the_last_run() -> None:
    """R2-03 through the reading threads of both programs: findings, search, stop and window."""
    findings, search = report("1.2"), encode_request(new_request())
    frames = [{"type": "payload", "id": "1", "n": 1, "payload": findings},
              {"type": "search", "id": request_id_of(search), "n": 2, "packet": search},
              {"type": "ask", "what": "stop", "n": 3}, {"type": "ask", "what": "window", "n": 4}]
    for restarted in (True, False):
        sender, before, after = (SerialChannel(name, Wire()) for name in "ABB")
        introduce(sender, before)
        for frame in frames:
            sender.send(frame)
        sender.accept(nack(before))
        again = sender._ser.lines[len(frames):]
        assert len(again) == len(frames)
        after.stream = after.stream if restarted else before.stream  # else: the control, nothing was restarted
        after._ser = Feed(*again)
        done = []
        note = lambda name: lambda _msg, reply: (done.append(name), reply(status="ok"))  # noqa: E731

        right = SerialReceiverManager(lambda *_a: {}, answers={"stop": note("stop"), "window": note("window")})
        rp = serial_link._RightPort(after)
        for line in again:
            right._handle_line(rp, line)
        assert rp.payloads.qsize() == (0 if restarted else 1)
        assert done == ([] if restarted else ["stop", "window"])

        left, done[:] = WorkstationComLink(port_factory=None, port_lister=list), []
        left._listener = serial_link._Listener(lambda packet: done.append(packet) or "accepted", "auto")
        left.answer("stop", note("stop"))
        left.answer("window", note("window"))
        channel = SerialChannel("B", Feed(*again))
        channel.stream = after.stream
        left._read_loop(channel)
        assert done == ([] if restarted else [search, "stop", "window"])


def test_held_up_nack_does_not_bring_the_old_findings_beside_the_corrected_ones() -> None:
    """R2-03 and F6: the right PC took the first findings, was started again, and does not know it any more."""
    ours, before, after = (SerialChannel(name, Wire()) for name in "ABB")
    got: list[str] = []
    right = SerialReceiverManager(lambda _p, raw: got.append(raw) or {"status": "applied"})
    rp = serial_link._RightPort(after)
    introduce(ours, before)
    first, corrected = report("1.2"), report("2.1")
    ours.send({"type": "payload", "id": "1", "n": 1, "payload": first})
    ours.accept(nack(before))
    for line in ours._ser.lines:
        right._handle_line(rp, line)
    introduce(ours, after)
    ours._ser.lines.clear()
    ours.send({"type": "payload", "id": "2", "n": 2, "payload": corrected})
    ours.accept(nack(before))
    ours.accept(nack(after))
    assert len(ours._ser.lines) == 2
    for line in ours._ser.lines:
        right._handle_line(rp, line)
    rp.payloads.put(None)
    right._payload_loop(rp)
    assert got == [corrected]


class Ponging:
    """A right PC that answers every ping with what `pongs` makes of its number."""

    def __init__(self, pongs) -> None:
        self.pongs, self.there = pongs, queue.Queue()

    def __call__(self, _port, baudrate=0):
        return self

    def write_line(self, text: str) -> None:
        msg = json.loads(text)
        for pong in self.pongs(msg["n"]) if msg.get("type") == "ping" and "n" in msg else ():
            self.there.put(json.dumps({"type": "pong", "app": "MammoSoonRight", **pong}))

    def read_line(self, _timeout: float = 0.25) -> str | None:
        try:
            return self.there.get(timeout=0.02)
        except queue.Empty:
            return None

    def close(self) -> None:
        pass


OLD_PONG = {"version": __version__, "features": ["crc", "to", "case"], "stream": "old"}
NEW_PONG = {"version": __version__, "features": ["crc", "to", "window"], "stream": "new"}


@pytest.mark.parametrize("pongs, known", [
    (lambda n: [{**OLD_PONG, "n": n - 1}], None),  # only the answer to an earlier ping: nobody is there yet
    (lambda n: [{**OLD_PONG, "n": n - 1}, {**NEW_PONG, "n": n}], ("new", {"crc", "to", "window"})),
    (lambda n: [{**NEW_PONG, "n": n}, {**OLD_PONG, "n": n - 1}], ("new", {"crc", "to", "window"})),
    (lambda _n: [{}], ("", set())),  # an older version does not repeat the number
], ids=["late", "late first", "late last", "older version"])
def test_only_the_answer_to_this_ping_says_who_is_there(pongs, known) -> None:
    """R2-05: that is what F8 and F12 go by, and to whom lines are sent."""
    left = WorkstationComLink(port_factory=Ponging(pongs), port_lister=lambda: ["COM5"], ping_timeout_s=0.1)
    with left._port_lock:
        channel, error = left._reach("auto")
    try:
        if known is None:
            assert channel is None and error == "NO_PEER" and left.peer is None and not left.knows("case")
            return
        time.sleep(0.1)
        assert (left.peer.stream, set(left.peer.features)) == known
        assert left.peer.old is (known[0] == "") and not left.knows("case")
        assert channel._peer_stream == known[0] and channel.peer_checks is bool(known[1])
        before = channel._peer
        channel.offer_reply({"type": "pong", "app": "MammoSoonRight", **OLD_PONG, "n": -1})
        assert channel._peer is before  # nor does a late one prolong anything
    finally:
        left.close()
        left._drop_channel()


def test_everything_at_once_on_a_bad_line(cable) -> None:
    """Findings, searches, questions and heartbeats together, on a line that damages many of them, but fewer
    than it takes for two sides to stop asking."""
    lock, written, spoiled = threading.Lock(), set(), []

    def spoil(text: str) -> str:
        with lock:
            if '"q":"' not in text or text in written:
                return text
            written.add(text)
            if len(written) % 5 or len(spoiled) == 18:
                return text
            spoiled.append(text)
            return text.replace('"mammo_serial":1', '"mammo_serial":7')

    def slow_report(_port: str, raw: str) -> dict:
        time.sleep(0.01)
        cable.reports.append(raw)
        return {"status": "applied"}

    cable.right._on_payload = slow_report
    for side in (cable.left, cable.right):
        side._port_factory = Noise(side._port_factory, spoil)
    cable.right.stop()  # opened before the noise
    cable.right._answers = {
        "open": lambda msg, reply: reply(status="same", id=msg["id"]),
        "draft": lambda msg, reply: threading.Timer(0.005, lambda: reply(status="ok", pid=msg["pid"])).start(),
    }
    cable.right.start()
    searches, wrong, stop = [], [], threading.Event()
    cable.listen(lambda packet_: searches.append(packet_) or "accepted")

    def ask(what: str, field: str) -> None:
        number = 0
        while not stop.is_set():
            number += 1
            time.sleep(0.005)
            answer = cable.left.ask(what, 0.5, **{field: str(number)})
            if answer is not None and answer[field] != str(number):
                wrong.append(answer)

    def search() -> None:
        while not stop.is_set():
            time.sleep(0.005)
            cable.right.send_search(encode_request(new_request()))

    threads = [threading.Thread(target=ask, args=a) for a in (("open", "id"), ("draft", "pid"))]
    threads.append(threading.Thread(target=search))
    for thread in threads:
        thread.start()
    reports = [report(f"{n}.5") for n in range(1, 16)]
    try:
        results = [cable.left.send_payload(text).status for text in reports]
    finally:
        stop.set()
        for thread in threads:
            thread.join(3.0)
    assert results == ["applied"] * len(reports) and cable.reports == reports
    assert not wrong and len(spoiled) > 5
    assert len(searches) == len({request_id_of(text) for text in searches}) > 0


# ---------------------------------------------------------------- C06: what one port has said counts for that one only


def test_port_that_has_not_answered_yet_is_sent_no_patient_data(qapp) -> None:
    """The cable is pulled out, and another device's port is tried while the right PC still counts as present."""
    bus, lines = MockSerialBus(), []
    bus.connect("COM3", "COM6")
    bus.silent_ports.add("COM4")
    factory = bus.make_factory("left")

    def listed(port, baudrate=115200):
        real = factory(port, baudrate)
        write = real.write_line
        real.write_line = lambda text: lines.append((port, text)) or write(text)
        return real

    case = lambda _msg, reply: reply(status="match")  # noqa: E731
    right = SerialReceiverManager(
        lambda *_a: {}, port_factory=bus.make_factory("right"), port_lister=lambda: ["COM6"], scan_interval_s=0.05,
        answers={"case": case, "draft": case, "window": case})
    left = WorkstationComLink(port_factory=listed, port_lister=lambda: bus.listed_ports("left"),
                              heartbeat_s=0.05, rescan_s=0.05, ping_timeout_s=0.1)
    right.start()
    try:
        left.keep_connected("auto")
        assert wait_for(lambda: left.knows("case") and left.port == "COM3")
        assert left.ask("case", 1.0, pid=PATIENT, date="2026-12-17")["status"] == "match"
        left._ping_timeout_s = 0.6  # COM4 is open and waited for this long
        bus.unplug("COM3", "COM6")
        assert wait_for(lambda: left._channel is not None and left._channel.port == "COM4")
        assert left._channel.is_open and left.peer is None and left.port == ""
        check_ = RisCheck(left.ask, left.knows)
        check_.look(PATIENT, "2026-12-17")
        process_until(lambda: False, 0.1)
        assert not left.knows("case")
        for what in ("case", "draft", "window"):
            assert left.ask(what, 0.05, pid=PATIENT, date="2026-12-17") is None
        there = [text for port, text in lines if port == "COM4"]
        assert there and all('"type":"ping"' in text and PATIENT not in text for text in there)
    finally:
        left.close()
        right.stop()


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


def test_result_of_an_earlier_request_for_the_same_order_does_not_hide_the_latest() -> None:
    """C04: the first search failed and its result comes only after the second has opened the images."""
    for earlier, latest, said_last in (("failed", "opened", "核對相符"), ("opened", "failed", "未能開片")):
        s, one, two, _ = sent_twice("accepted")
        s.service._stop = threading.Event()  # running
        s.service.note_result(two, latest, False)
        s.run()
        s.service.note_result(one, earlier, False)
        s.run()
        assert said_last in s.said[-1][0]
        s.service.note_result(one, earlier, False)
        # It is still wanted, so that it can be called off
        assert s.post.requester.order_state["wanted"] == [one, two]


def test_earlier_request_for_the_same_order_still_warns_when_a_person_has_to_look() -> None:
    s, one, two, _ = sent_twice("accepted")
    s.service._stop = threading.Event()
    s.service.note_result(two, "opened", False)
    s.service.note_result(one, "failed", True)
    s.run()
    assert len(s.service.warnings) == 1 and "人工確認" in s.service.warnings[0]


def dropped_by(what: str, bench: Bench, second: SearchRequest) -> None:
    receiver = bench.receiver
    {
        "findings": lambda: receiver.set_blocked(True), "calibration": lambda: receiver.set_paused(True),
        "off": receiver.stop, "right PC": receiver.halt, "cancel": lambda: receiver.cancel(second.request_id),
        "heartbeat": lambda: receiver.note_order(*origin_of(second.request_id), []),
        "newer": lambda: receiver.submit(encode_request(new_request("3"))),
        "unsafe": lambda: setattr(bench, "outcome", SearchOutcome("failed", "x", safe_to_continue=False)),
    }[what]()


@pytest.mark.parametrize("what", ["findings", "calibration", "off", "right PC", "cancel", "heartbeat", "newer", "unsafe"])
def test_accepted_search_that_never_started_is_reported_once(what) -> None:
    """C08: the right PC has been told "accepted", so it must hear how that ended."""
    bench, first, second = Bench(), new_request("1"), new_request("2")
    # Whoever is told may ask something here at once
    bench.receiver._notify = lambda event: (bench.receiver.searching, bench.receiver.cancel("0" * 32),
                                            bench.events.append(event))

    def during(_control) -> None:
        if len(bench.ran) == 1:
            assert bench.receiver.submit(encode_request(second)) == "accepted"
            dropped_by(what, bench, second)

    bench.during = during
    bench.receiver.submit(encode_request(first))
    bench.work()
    bench.receiver.stop()
    told = [(e.kind, e.outcome.status) for e in bench.events if e.request == second]
    assert told == [("dropped", "superseded" if what == "newer" else "cancelled")]
    assert [r.accession for r in bench.ran] == (["1", "3"] if what == "newer" else ["1"])
    assert bench.receiver.cancel(second.request_id) == "cancelled"


def test_dropped_search_reaches_the_right_pc(rig, qapp) -> None:  # noqa: F811
    r = rig()
    r.link.replies = {"result": {"status": "ok"}}
    r.auto.set_enabled(True)
    go, search = threading.Event(), r.auto._search
    r.auto.receiver._run = lambda *a: go.wait(5) and search(*a)
    first, second = packet(), packet()
    assert r.link.handle(first) == r.link.handle(second) == "accepted"
    r.popup_open = True
    r.auto._tick()
    go.set()

    def told() -> list:
        return [(f["id"], f["status"], f["check"]) for what, f in getattr(r.link, "asked", []) if what == "result"]

    assert process_until(lambda: len(told()) == 2)
    assert sorted(told()) == sorted([
        (request_id_of(second), "cancelled", False), (request_id_of(first), "superseded", False)])


def waiting_at_the_end(r) -> tuple[str, threading.Event]:
    """One search runs and another one has been accepted. The second, and what lets the first go on."""
    r.auto.set_enabled(True)
    go, search = threading.Event(), r.auto._search
    r.auto.receiver._run = lambda *a: go.wait(5) and search(*a)
    first, second = packet(), packet()
    assert r.auto.receiver.submit(first) == r.auto.receiver.submit(second) == "accepted"
    return request_id_of(second), go


def test_waiting_search_is_reported_before_the_program_ends(rig, qapp, monkeypatch, cable) -> None:  # noqa: F811
    """R2-06: over a real link, and without the GUI thread doing anything after shutdown()."""
    told, open_then = [], []

    def result(msg, reply) -> None:
        def later() -> None:  # not on the reading thread, which has to answer the heartbeats
            open_then.append(cable.left._closed)
            told.append((msg["id"], msg["status"], msg["check"]))
            reply(status="ok")

        threading.Timer(0.5, later).start()

    cable.right._answers = {"result": result}
    monkeypatch.setattr("test_auto_retrieval.Link", lambda: cable.left)
    r = rig()
    cable.left.keep_connected("auto")
    second, go = waiting_at_the_end(r)
    assert wait_for(lambda: cable.left.knows("result"))
    started = time.monotonic()
    r.auto.shutdown()
    assert time.monotonic() - started < 0.4  # the GUI thread does not wait for the answer
    assert r.auto.receiver.submit(packet()) == "disabled"
    assert wait_for(lambda: cable.left._closed)
    assert told == [(second, "cancelled", False)] and open_then == [False]
    go.set()
    assert wait_for(lambda: not r.auto.receiver.searching)


@pytest.mark.parametrize("answers_", [False, True])
def test_end_of_the_program_waits_for_a_silent_right_pc_only_so_long(rig, qapp, monkeypatch, answers_) -> None:  # noqa: F811
    r, asked, last = rig(), threading.Event(), []
    release = threading.Event()
    monkeypatch.setattr(auto_retrieval, "_LAST_RESULTS_S", 0.1)
    monkeypatch.setattr(r.link, "knows", lambda _what: answers_)
    r.auto._results._knows = r.link.knows
    r.auto._results._ask = lambda *_a, **_f: asked.set() or release.wait(5) and None
    r.auto._spawn_last = last.append
    _, go = waiting_at_the_end(r)
    r.auto.shutdown()
    assert r.link.handle is None
    if not answers_:  # nobody to tell: closed at once, as ever
        assert r.link.closed and not last and not asked.is_set()
    else:
        assert not r.link.closed and len(last) == 1
        started = time.monotonic()
        last.pop()()
        assert r.link.closed and time.monotonic() - started < 1.0
    release.set()
    go.set()
    assert wait_for(lambda: not r.auto.receiver.searching)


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
    assert PATIENT not in text and "2026-12-17" not in text and set(json.loads(text)) == {
        "version", "ticks", "numbers", "done"}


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
        seen.append(control())
        bench.receiver.note_order(origin.sender, origin.number, [])
        seen.append(control())

    bench.during = during
    bench.receiver.submit(encode_request(request))
    bench.work()
    assert seen == [False, False, True]
    assert bench.receiver.cancel(request.request_id) == "cancelled"


@pytest.mark.parametrize("route", ["com", "clipboard"])
def test_search_that_arrives_after_the_heartbeat_that_called_it_off_is_refused(route) -> None:
    """C01: it waited on the clipboard while findings were entered, and the cancel was lost."""
    bench, request = Bench(), new_request()
    origin = origin_of(request.request_id)
    if route == "clipboard":
        bench.receiver.set_blocked(True)
        bench.clip.put(encode_request(request))
        bench.receiver.poll_clipboard()
    bench.receiver.note_order(origin.sender, origin.number, [])
    bench.receiver.note_order(origin.sender, origin.number - 1, [])  # an older one changes nothing
    bench.receiver.note_order(origin.sender, origin.number, [request.request_id])
    if route == "clipboard":
        bench.receiver.set_blocked(False)
        bench.receiver.poll_clipboard()
    else:
        assert bench.receiver.submit(encode_request(request)) == "cancelled"
    assert not bench.jobs and bench.receiver.cancel(request.request_id) == "cancelled"
    # A newer one, which that heartbeat could not know, is taken
    assert bench.receiver.submit(encode_request(new_request("2"))) == "accepted"


def test_wanted_search_is_taken_whatever_came_before_it() -> None:
    bench, (first, second) = Bench(), (new_request("1"), new_request("2"))
    sender, number = origin_of(second.request_id)
    bench.receiver.note_order(sender, number, [first.request_id, second.request_id])  # sent twice for one order
    assert bench.receiver.submit(encode_request(first)) == "accepted"
    bench.receiver.note_order(sender, number - 2, [])
    assert bench.receiver.submit(encode_request(second)) == "accepted"
    bench.receiver.note_order(sender, number + 1, [])  # called off, and one more made meanwhile
    third = SearchRequest(f"{sender}80008{number + 2:015x}", PATIENT, "3", "2026-12-17")
    bench.work()
    assert second not in bench.ran and bench.receiver.cancel(second.request_id) == "cancelled"
    assert bench.receiver.submit(encode_request(third)) == "accepted"


@pytest.mark.parametrize("waiting", [False, True])
def test_search_of_a_right_pc_that_was_started_again_is_called_off(waiting) -> None:
    """C02: the new run says that it wants nothing, and answers "unknown" when asked about the old one's."""
    bench, seen, requests = Bench(), [], [new_request("1"), new_request("2")]

    def during(control) -> None:
        if waiting:
            assert bench.receiver.submit(encode_request(requests[1])) == "accepted"
        bench.receiver.note_order("ef" * 6, 0, [])
        seen.append((control(), control.begin_opening()))

    bench.during = during
    bench.receiver.submit(encode_request(requests[0]))
    bench.work()
    assert seen == [(True, False)] and len(bench.ran) == 1
    for request in requests[:1 + waiting]:
        assert bench.receiver.cancel(request.request_id) == "cancelled"
    assert bench.receiver.submit(encode_request(requests[1])) in ("stale", "cancelled")
    fresh = SearchRequest(f"{'ef' * 6}80008{1:015x}", PATIENT, "3", "2026-12-17")
    bench.during = lambda _c: None
    assert bench.receiver.submit(encode_request(fresh)) == "accepted"


def test_search_of_another_program_is_not_the_right_pcs_to_call_off() -> None:
    """tools/RisSearchSender.ps1 gives random ids, which no heartbeat can name."""
    bench, seen = Bench(), []

    def during(control) -> None:
        bench.receiver.note_order("ef" * 6, 10_000, [])
        seen.append(control())

    bench.during = during
    assert bench.receiver.submit(encode_request(SearchRequest("0" * 32, PATIENT, "1", "2026-12-17"))) == "accepted"
    bench.work()
    assert seen == [False]


@pytest.mark.parametrize("ordered", [True, False])
@pytest.mark.parametrize("became", ["taken", "cancelled", "busy", "paused", "disabled"])
def test_same_request_after_the_workstation_was_restarted(tmp_path, became, ordered) -> None:
    """C02: the newest one is not searched for again, unless it was only refused for now."""
    path = tmp_path / "order.json"
    request = new_request() if ordered else SearchRequest("0" * 32, PATIENT, "1", "2026-12-17")
    text = encode_request(request)
    r = receiver(SearchOrderStore(path))
    if became != "disabled":
        r.start()
    r.set_blocked(became == "busy")
    r.set_paused(became == "paused")
    if became == "cancelled":
        r.cancel(request.request_id)
    else:
        assert r.submit(text) == {"taken": "accepted"}.get(became, became)
    assert r.flush(3.0)

    again = receiver(SearchOrderStore(path))
    again.start()
    if became in ("taken", "cancelled"):
        assert again.submit(text) == "unknown" and not again.searching
        assert again.cancel(request.request_id) == "unknown"  # it may have been opened before
    else:
        assert again.submit(text) == "accepted"
    assert again.submit(encode_request(new_request())) == "accepted"


def test_order_file_holds_nothing_but_ids_and_reads_one_without_them(tmp_path) -> None:
    path = tmp_path / "order.json"
    path.write_text('{"version":1,"ticks":5,"numbers":[["abababababab",7]]}', encoding="utf-8")
    store = SearchOrderStore(path)
    assert store.load() == NewestSearch(5, (("ab" * 6, 7),))
    r = receiver(store)
    r.cancel(PATIENT)  # whatever a cancel may name
    for _ in range(40):
        r.cancel(new_request().request_id)
    assert r.flush(3.0)
    text = path.read_text(encoding="utf-8")
    assert PATIENT not in text and len(json.loads(text)["done"]) == 32 and len(store.load().done) == 32


def test_flush_waits_for_the_last_order_but_not_for_ever(tmp_path) -> None:
    jobs = []
    store = SearchOrderStore(tmp_path / "o.json", spawn=jobs.append)
    assert store.flush(0.0)
    store.save(NewestSearch(1))
    started = time.monotonic()
    assert not store.flush(0.05) and time.monotonic() - started < 1.0
    threading.Timer(0.05, jobs.pop()).start()
    assert store.flush(3.0) and store.load() == NewestSearch(1)


def on_clipboard(store, clip: Clip) -> tuple[SearchReceiver, list]:
    jobs: list = []
    r = SearchReceiver(lambda *_a: SearchOutcome("opened", "ok"), lambda _e: None, read_clipboard=clip.read,
                       read_sequence=lambda: clip.seq, spawn=jobs.append, order=store)
    r.start()
    return r, jobs


@pytest.mark.parametrize("taken_before", [True, False])
@pytest.mark.parametrize("route", ["com", "clipboard"])
def test_search_called_off_before_it_arrived_stays_so_after_a_restart(tmp_path, route, taken_before) -> None:
    """R2-01: the cancel was lost, the heartbeat came, and the clipboard delivers only after the restart."""
    path, clip = tmp_path / "order.json", Clip()
    earlier, late, wanted = new_request("1"), new_request("2"), new_request("3")
    sender, number = origin_of(wanted.request_id)
    r, _ = on_clipboard(SearchOrderStore(path), clip)
    if taken_before:
        assert r.submit(encode_request(earlier)) == "accepted"
    r.note_order(sender, number, [wanted.request_id])
    r.stop()
    assert r.flush(3.0)
    text = path.read_text(encoding="utf-8")
    assert json.loads(text)["told"] == {"sender": sender, "upto": number, "wanted": [wanted.request_id]}
    assert PATIENT not in text and "2026-12-17" not in text

    again, jobs = on_clipboard(SearchOrderStore(path), clip)

    def arrives(request: SearchRequest) -> bool:
        before = len(jobs)
        if route == "com":
            again.submit(encode_request(request))
        else:
            clip.put(encode_request(request))
            again.poll_clipboard()
        started = len(jobs) > before
        if started:
            jobs.pop()()
        return started

    assert not arrives(late) and again.cancel(late.request_id) == "cancelled"
    # An older heartbeat, or one that was made at the same time, does not bring it back
    another = SearchRequest(late.request_id[:-15] + f"{number - 1:015x}", PATIENT, "2", "2026-12-17")
    again.note_order(sender, number - 1, [another.request_id])
    again.note_order(sender, number, [late.request_id])
    assert not arrives(late)
    # Those that are still wanted, and later ones, are taken
    assert not arrives(earlier)


@pytest.mark.parametrize("route", ["com", "clipboard"])
def test_wanted_and_later_searches_are_taken_after_a_restart(tmp_path, route) -> None:
    path, clip = tmp_path / "order.json", Clip()
    _off, wanted, later = new_request("1"), new_request("2"), new_request("3")
    sender, number = origin_of(wanted.request_id)
    r, _ = on_clipboard(SearchOrderStore(path), clip)
    r.note_order(sender, number, [wanted.request_id])
    assert r.flush(3.0)
    again, jobs = on_clipboard(SearchOrderStore(path), clip)
    for request in (wanted, later):
        if route == "com":
            assert again.submit(encode_request(request)) == "accepted"
        else:
            clip.put(encode_request(request))
            again.poll_clipboard()
        jobs.pop()()
        assert again.cancel(request.request_id) == "finished" and not jobs


def test_heartbeat_is_only_written_down_when_it_says_something_new(tmp_path) -> None:
    saved_, request = [], new_request()
    sender, number = origin_of(request.request_id)
    r = receiver(SimpleNamespace(load=NewestSearch, save=saved_.append, flush=lambda _s: True))
    for wanted in ([request.request_id], [request.request_id], [], [], [request.request_id]):
        r.note_order(sender, number, wanted)
    assert [(n.told_by, n.told_upto, n.wanted) for n in saved_] == [
        (sender, number, (request.request_id,)), (sender, number, ())]


@pytest.mark.parametrize("told", [
    None, [], {}, {"sender": PATIENT, "upto": 1, "wanted": []}, {"sender": "ab" * 6, "upto": "1", "wanted": []},
    {"sender": "ab" * 6, "upto": 1, "wanted": [PATIENT]}, {"sender": "ab" * 6, "upto": True, "wanted": []},
    {"sender": "ab" * 6, "upto": 1, "wanted": None},
])
def test_unusable_heartbeat_in_the_order_file_does_not_cost_the_rest(tmp_path, told) -> None:
    path = tmp_path / "order.json"
    path.write_text(json.dumps({"version": 1, "ticks": 5, "numbers": [["ab" * 6, 7]], "done": ["0" * 32],
                                "told": told}), encoding="utf-8")
    assert SearchOrderStore(path).load() == NewestSearch(5, (("ab" * 6, 7),), ("0" * 32,))


def locked(*_a) -> None:
    raise PermissionError("in use by another program")


def test_flush_does_not_call_a_failed_write_saved(tmp_path, monkeypatch) -> None:
    """R2-04: the thread that writes is done, but the disk still has what was there before."""
    store, replace = SearchOrderStore(tmp_path / "o.json"), os.replace
    store.save(NewestSearch(20))
    assert store.flush(3.0) and store.problem == ""
    monkeypatch.setattr(os, "replace", locked)
    store.save(NewestSearch(21))
    started = time.monotonic()
    assert not store.flush(0.3) and time.monotonic() - started < 1.0
    assert store.problem == "PermissionError" and store.load() == NewestSearch(20)
    # The file is free again: the last one is written, although nothing new has been handed over
    monkeypatch.setattr(os, "replace", replace)
    assert store.flush(3.0) and store.problem == "" and store.load() == NewestSearch(21)


def test_flush_tries_again_while_there_is_time(tmp_path, monkeypatch) -> None:
    store, replace, tries = SearchOrderStore(tmp_path / "o.json"), os.replace, []
    monkeypatch.setattr(os, "replace", lambda *a: tries.append(1) or (replace(*a) if len(tries) == 3 else locked()))
    store.save(NewestSearch(21))
    assert store.flush(3.0) and len(tries) == 3 and store.load() == NewestSearch(21)


def test_flush_that_ran_out_of_time_is_told_from_an_error(tmp_path) -> None:
    jobs: list = []
    store = SearchOrderStore(tmp_path / "o.json", spawn=jobs.append)
    store.save(NewestSearch(1))
    assert not store.flush(0.05) and store.problem == "timeout"
    jobs.pop()()
    assert store.flush(0.0) and store.problem == ""


@pytest.mark.parametrize("why", ["error", "timeout"])
def test_program_does_not_receive_by_itself_after_the_order_was_not_saved(rig, qapp, monkeypatch, tmp_path, why) -> None:  # noqa: F811
    monkeypatch.setattr(auto_retrieval, "_FLUSH_S", 0.2)
    r, jobs = rig(), []
    r.auto.receiver._order = store = SearchOrderStore(
        tmp_path / "order.json", **({"spawn": jobs.append} if why == "timeout" else {}))
    r.auto.set_enabled(True)
    with monkeypatch.context() as m:
        if why == "error":
            m.setattr(os, "replace", locked)
        r.auto.receiver.cancel(new_request().request_id)
        started = time.monotonic()
        r.auto.shutdown()
        assert time.monotonic() - started < 1.5
    assert store.load() == NewestSearch() and "無法儲存叫片順序" in r.balloons[-1][0] and r.balloons[-1][1]
    log = (tmp_path / "search-order-errors.log").read_text(encoding="utf-8")
    assert ("PermissionError" if why == "error" else "timeout") in log
    for work in jobs:
        work()

    again = rig(**saved(r))
    assert again.config["auto_retrieval"] is True  # only the note says so
    again.auto.restore()
    assert not again.auto.receiver.enabled and again.config["auto_retrieval"] is False
    assert "無法儲存叫片順序" in again.balloons[-1][0] and again.config["auto_open_images"] is True
    again.auto.set_enabled(True)  # the user has looked
    third = rig(**saved(again))
    third.auto.restore()
    assert third.auto.receiver.enabled


@pytest.mark.parametrize("settings_too", [False, True])
def test_order_and_note_that_cannot_be_written_switch_receiving_off_in_the_settings(
        rig, qapp, monkeypatch, settings_too) -> None:  # noqa: F811
    r = rig()
    r.auto.set_enabled(True)
    monkeypatch.setattr(r.auto.receiver, "flush", lambda _s: False)
    monkeypatch.setattr(r.auto._unsaved_note, "_write", lambda: False)
    if settings_too:  # nothing at all can be written: it must not promise anything
        monkeypatch.setattr(r.auto, "_save", lambda _changes: False)
    r.auto.shutdown()
    assert r.config["auto_retrieval"] is settings_too
    assert ("不會自動接收" in r.balloons[-1][0]) is not settings_too


def test_saved_order_leaves_nothing_in_the_way(rig, qapp, tmp_path) -> None:  # noqa: F811
    r = rig()
    r.auto.receiver._order = SearchOrderStore(tmp_path / "order.json")
    r.auto.set_enabled(True)
    r.auto.receiver.cancel(new_request().request_id)
    r.auto.shutdown()
    again = rig(**saved(r))
    again.auto.restore()
    assert again.auto.receiver.enabled and not again.balloons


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


@pytest.mark.parametrize("answer", ["cancelled", "not_received", "finished", "unknown"])
def test_warning_for_a_request_from_the_clipboard_stays_as_it_is(answer) -> None:
    """Whoever answers speaks for itself only; another workstation may have it from the clipboard."""
    s, _ = sent_search("no_listener")
    s.row = row("2")
    s.run(1.0)
    before = s.service.warnings
    s.said.clear()
    s.post.cancel_answer = answer
    s.run(30.0)
    assert s.service.warnings == before and "未確認取消" in before[0]
    assert not any("已確認" in text for text, _ in s.said)


def test_cancel_of_a_request_from_the_clipboard_is_repeated_until_a_workstation_has_heard_it() -> None:
    s, rid = sent_search("no_listener")
    s.row = row("2")
    s.run(10.0)
    assert s.post.cancelled.count(rid) >= 3  # nobody there
    s.post.cancel_answer = "unknown"  # one is back and refuses it from now on; that is all it can say
    s.run(31.0)
    asked = s.post.cancelled.count(rid)
    s.run(60.0)
    assert s.post.cancelled.count(rid) == asked and all(s.post.by_clipboard)


def test_late_answer_that_a_request_from_the_clipboard_is_being_opened_is_shown() -> None:
    s, _ = sent_search("no_listener")
    s.row = row("2")
    s.run(1.0)
    s.post.cancel_answer = "opening"
    s.run(8.0)
    assert len(s.service.warnings) == 1 and "已開始開啟" in s.service.warnings[0] and s.said[-1][1]


def sent_twice(first: str, second: str = "accepted") -> tuple[Station, str, str, dict[str, str]]:
    """The same order asked for twice, and RIS has left it since. How each cancel is answered is in the last."""
    s, one = sent_search(first, second)
    s.service.send_again()
    s.run()
    two, said = request_id_of(s.post.packets[-1]), {}
    assert one != two
    s.post.requester._cancel_com = lambda rid, _by_clipboard: s.post.cancelled.append(rid) or said.get(
        rid, "no_listener")
    return s, one, two, said


def test_one_confirmed_request_does_not_speak_for_another_from_the_clipboard() -> None:
    """C03: the first went by clipboard, the second by COM, and only the second is confirmed."""
    s, one, two, said = sent_twice("no_listener")
    s.row = row("2")
    s.run(1.0)
    assert len(s.service.warnings) == 1
    s.said.clear()
    said.update({one: "unknown", two: "cancelled"})
    s.run(30.0)
    assert s.post.cancelled.count(two) == 2  # settled
    assert len(s.service.warnings) == 1 and "未確認取消" in s.service.warnings[0]
    assert not any("已確認" in text for text, _ in s.said)


@pytest.mark.parametrize("acknowledged", [False, True])
def test_warning_is_confirmed_only_when_every_request_is(acknowledged) -> None:
    s, one, two, said = sent_twice("accepted")
    s.row = row("2")
    s.run(1.0)
    if acknowledged:
        s.service.acknowledge(1)
    s.said.clear()
    said[two] = "cancelled"
    s.run(10.0)
    assert not any("已確認" in text for text, _ in s.said) and "已確認" not in "".join(s.service.warnings)
    said[one] = "cancelled"
    s.run(31.0)
    assert ("已確認：左機沒有開啟上一筆影像", False) in s.said
    assert s.service.warnings == (() if acknowledged else ("已確認：左機沒有開啟上一筆影像",))


@pytest.mark.parametrize("known_at_once", [False, True])
def test_a_request_that_may_have_opened_the_images_outweighs_one_that_has_not(known_at_once) -> None:
    s, one, two, said = sent_twice("accepted")
    if known_at_once:
        said[two] = "finished"
    s.row = row("2")
    s.run(1.0)
    said.update({one: "cancelled", two: "finished"})
    s.run(31.0)
    assert len(s.service.warnings) == 1 and "可能已開啟" in s.service.warnings[0]
    assert not any("沒有開啟" in text for text, _ in s.said)


def test_result_from_one_workstation_does_not_settle_a_request_from_the_clipboard() -> None:
    s, rid = sent_search("no_listener")
    s.service._stop = threading.Event()  # running
    s.row = row("2")
    s.run(1.0)
    s.service.note_result(rid, "cancelled", False)
    s.run(5.0)
    assert "未確認取消" in s.service.warnings[0] and s.post.cancelled.count(rid) >= 2


class TwoLefts:
    """The first workstation takes the search and its answer is lost, so the second one is sent it as well.
    RIS has left the order since, and the first has been unplugged."""

    def __init__(self) -> None:
        self.manager = SerialReceiverManager(lambda *_a: {})
        self.first = FakePort(self.manager, "COM1", "1" * 32, None)
        self.second = FakePort(self.manager, "COM2", "2" * 32, *["accepted"] * 5)
        self.station = s = Station()
        requester = s.post.requester
        requester._send_com, requester._cancel_com = self.manager.send_search, self.manager.cancel_search
        requester._only_one_has = self.manager.sent_to_one
        s.run()
        s.row = row("1")
        s.run()
        self.rid = requester._latest
        assert not s.post.clip.writes and not self.manager.sent_to_one(self.rid)
        s.service._stop = threading.Event()  # running
        self.first.is_open = False
        s.row = row("2")
        s.run(1.0)
        assert self.second.asked == [self.rid] and len(self.warnings) == 1 and "未確認取消" in self.warnings[0]
        s.said.clear()

    @property
    def warnings(self) -> tuple[str, ...]:
        return self.station.service.warnings

    def result(self, status: str, check_images: bool = False) -> None:
        self.station.service.note_result(self.rid, status, check_images)
        self.station.run(1.0)

    def first_is_back(self, answer: str) -> None:
        FakePort(self.manager, "COM3", self.first.session).cancel_answer = answer
        self.station.run(31.0)


def test_result_of_the_second_workstation_does_not_speak_for_the_silent_first_one() -> None:
    """R2-02."""
    two = TwoLefts()
    two.result("cancelled")
    two.station.run(30.0)
    assert len(two.warnings) == 1 and "未確認取消" in two.warnings[0]
    assert not any("已確認" in text for text, _ in two.station.said)
    two.first_is_back("cancelled")  # now both have said so
    assert two.warnings == ("已確認：左機沒有開啟上一筆影像",)


@pytest.mark.parametrize("answer, said", [("finished", "可能已開啟"), ("opening", "已開始開啟")])
def test_first_workstation_that_comes_back_may_have_opened_the_images(answer, said) -> None:
    two = TwoLefts()
    two.result("cancelled")
    two.first_is_back(answer)
    assert len(two.warnings) == 1 and said in two.warnings[0]


@pytest.mark.parametrize("settled", [False, True])
def test_first_workstation_still_warns_after_the_result_of_the_second(settled) -> None:
    two = TwoLefts()
    two.result("cancelled")
    if settled:
        two.first_is_back("cancelled")
    two.result("opened")
    assert "未確認取消" in two.warnings[0] if not settled else "可能已開啟" in two.warnings[0]
    for _ in range(3):  # said again: once is enough
        two.result("failed", True)
    assert len(two.warnings) == 2 and "人工確認" in two.warnings[1]
    two.result("cancelled")
    assert len(two.warnings) == 2 and not any("沒有開啟" in text for text in two.warnings)


def test_result_of_the_only_workstation_still_settles_the_cancel() -> None:
    s, rid = sent_search()
    s.service._stop = threading.Event()
    s.row = row("2")
    s.run(1.0)
    s.service.note_result(rid, "cancelled", False)
    s.run(1.0)
    assert s.service.warnings == ("已確認：左機沒有開啟上一筆影像",)


def test_two_results_at_once_that_need_a_person_warn_once() -> None:
    s, rid = sent_search()
    together = threading.Barrier(8)
    threads = [threading.Thread(target=lambda: (together.wait(), s.service.note_result(rid, "failed", True)))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(s.service.warnings) == 1


def test_which_searches_went_to_one_workstation_only(make_controller) -> None:  # noqa: F811
    manager, request = SerialReceiverManager(lambda *_a: {}), new_request()
    assert not manager.sent_to_one(request.request_id)  # not known, or forgotten
    first = FakePort(manager, "COM1", "1" * 32, None)
    manager.send_search(encode_request(request))
    assert manager.sent_to_one(request.request_id)
    first.is_open = False
    FakePort(manager, "COM3", "1" * 32, "duplicate")  # the same program at another port
    manager.send_search(encode_request(request))
    assert manager.sent_to_one(request.request_id)

    unnamed = new_request()
    FakePort(manager, "COM3", "", None)
    FakePort(manager, "COM4", "", "accepted")
    manager.send_search(encode_request(unnamed))
    assert not manager.sent_to_one(unnamed.request_id)

    ctrl = make_controller()
    ctrl._serial_mgr.sent_to_one = lambda rid: rid == "one"
    asks = ctrl._image_service._requester._only_one_has
    assert asks("one") and not asks("two")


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


def saved(r) -> dict:
    """The settings as another run of the program will find them."""
    return {key: r.config[key] for key in ("auto_retrieval", "auto_open_images")}


@pytest.mark.parametrize("end", ["shutdown", "crash", "shutdown before the note"])
def test_stop_holds_after_a_restart_although_the_window_had_no_time_for_it(rig, qapp, end) -> None:  # noqa: F811
    """C07: "stopped" has been answered, and the program ends before its GUI thread hears of it."""
    r, said, later = rig(), [], []
    if end == "shutdown before the note":
        r.auto._spawn = later.append
    r.auto.set_enabled(True)
    r.link.answers["stop"]({}, lambda **f: said.append(f))
    assert said == ([] if later else [{"status": "stopped", "kept": True}])
    assert r.config["auto_retrieval"] is True  # not saved yet
    if end != "crash":
        r.auto.shutdown()
    for work in later:
        work()

    again = rig(**saved(r))
    again.auto.restore()
    assert not again.auto.receiver.enabled and not again.auto._act_enable.isChecked()
    assert again.config["auto_retrieval"] is False and again.config["auto_open_images"] is True
    # Only the user there can switch it on, and then it stays on
    again.auto.set_enabled(True)
    process_until(lambda: False, 0.05)
    third = rig(**saved(again))
    third.auto.restore()
    assert third.auto.receiver.enabled


def test_stop_that_was_undone_here_at_once_leaves_nothing_behind(rig, qapp) -> None:  # noqa: F811
    r, later = rig(), []
    r.auto._spawn = later.append
    r.auto.set_enabled(True)
    r.link.answers["stop"]({}, lambda **_f: None)
    r.auto.set_enabled(True)
    later.pop()()
    process_until(lambda: False, 0.05)
    assert r.auto.receiver.enabled
    again = rig(**saved(r))
    again.auto.restore()
    assert again.auto.receiver.enabled


def test_stop_that_could_not_be_written_says_so(rig, qapp, monkeypatch) -> None:  # noqa: F811
    r, said = rig(), []
    r.auto.set_enabled(True)
    monkeypatch.setattr(r.auto._stop_note, "_write", lambda: False)
    r.link.answers["stop"]({}, lambda **f: said.append(f))
    assert said == [{"status": "stopped", "kept": False}] and not r.auto.receiver.enabled
    text, look = left_pc.describe_stop(answers(**said[0]))
    assert look and "重新啟動後可能恢復" in text
    assert left_pc.describe_stop(answers(status="stopped", kept=True)) == left_pc.describe_stop(answers(status="stopped"))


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


OPENED, NOT_KEPT, UNSURE = "請核對左機目前的病人", "重新啟動後可能恢復", "無法確認"


@pytest.mark.parametrize("replies, said", [
    ([dict(status="opening", kept=False)], {OPENED, NOT_KEPT}),
    ([dict(status="opening", kept=True)], {OPENED}),
    ([dict(status="opening", kept=True), dict(status="stopped", kept=False)], {OPENED, NOT_KEPT}),
    ([dict(status="stopped", kept=True), dict(status="opening", kept=True)], {OPENED}),
    ([dict(status="opening", kept=False), None], {OPENED, NOT_KEPT, UNSURE}),
    ([dict(status="stopped", kept=False), None], {NOT_KEPT, UNSURE}),
    ([dict(status="stopped", kept=True), None], {UNSURE}),
    ([dict(status="stopped", kept=True), dict(status="off", kept=True)], set()),
])
def test_everything_that_needs_somebody_after_a_stop_is_said(replies, said) -> None:
    """R2-07: the images that may have been opened come first."""
    text, look = left_pc.describe_stop([LeftAnswer(f"COM{i}", reply) for i, reply in enumerate(replies, 3)])
    assert {part for part in (OPENED, NOT_KEPT, UNSURE) if part in text} == said and look is bool(said)
    assert OPENED not in said or OPENED in text.split("\n")[0]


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
