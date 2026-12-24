"""Findings sent to the right PC while RIS is slow: both sides show the same, and nothing is added twice."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox
from test_serial_link import MockSerialBus

from app import config as rp_config
from app.main import RightPcController
from app.stats_store import StatsStore
from app.ui_main_window import RightPcMainWindow
from workstation import serial_link
from workstation.config import load_config
from workstation.ocr_engine import CaptureResult
from workstation.schema import decode_payload_meta, encode_payload, payload_content
from workstation.serial_link import SerialReceiverManager, WorkstationComLink, encode_frame
from workstation.ui_popup import PopupWindow

PID, OTHER = "0012345", "9999999"
SLOW_S = 1.4  # longer than the workstation used to wait


def finding(distance: str = "2.5") -> dict:
    return {"type": "arch", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": distance}


def payload(*distances: str, pid: str = PID) -> str:
    return encode_payload([finding(d) for d in distances or ("2.5",)], "2026-12-17", [pid])


def payload_id(text: str) -> str:
    return str(decode_payload_meta(text)["id"])


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    return bool(condition())


class RightPc:
    """The right PC as the cable shows it: like RightPcController, but without windows."""

    def __init__(self) -> None:
        self.ris_pid = PID
        self.slow_s = 0.0
        self.added: list[str] = []  # the distance of every finding on the form
        self.states: dict[str, str] = {}
        self.held: dict[str, str] = {}
        self.got: list[str] = []

    def take(self, _port: str, text: str) -> dict:
        self.got.append(payload_id(text))
        time.sleep(self.slow_s)
        return self.apply(text)

    def apply(self, text: str, force: bool = False) -> dict:
        meta, rid = decode_payload_meta(text), payload_id(text)
        if self.states.get(rid) != "applied":
            if meta["pidCandidates"] != [self.ris_pid] and not force:
                self.states[rid], self.held[rid] = "mismatch", text
            else:
                self.states[rid] = "applied"
                self.added += [f["distance"] for f in meta["findings"]]
        return self.state(rid)

    def state(self, rid: str) -> dict:
        return {"status": self.states.get(rid, "unknown"), "risPid": self.ris_pid}


class Bench:
    def __init__(self, right: RightPc, **options) -> None:
        self.right = right
        self.bus = MockSerialBus()
        self.bus.connect("COM5", "COM6")
        self.manager = SerialReceiverManager(
            right.take, payload_state=right.state, port_factory=self.bus.make_factory("right"),
            port_lister=lambda: self.bus.listed_ports("right"), scan_interval_s=0.05)
        self.link = WorkstationComLink(
            port_factory=self.bus.make_factory("left"), port_lister=lambda: self.bus.listed_ports("left"),
            **{"follow_every_s": 0.05, **options})
        self.manager.start()
        assert wait_for(lambda: self.manager._open_ports)

    def lose(self, *kinds: str) -> None:
        """These answers of the right PC do not arrive."""
        real = SerialReceiverManager._tell
        self.manager._tell = lambda rp, kind, *a, **k: None if kind in kinds else real(rp, kind, *a, **k)

    def older_right_pc(self) -> None:
        """Before "payload_received" and "payload_query" were added."""
        self.lose("payload_received", "payload_state")

    def close(self) -> None:
        self.link.close()
        self.manager.stop()


@pytest.fixture
def make_bench():
    made = []

    def make(**options) -> Bench:
        made.append(Bench(RightPc(), **options))
        return made[-1]

    yield make
    for bench in made:
        bench.close()


# ---------------------------------------------------------------- the link


def test_slow_right_pc_says_at_once_that_it_has_them_and_the_outcome_later(make_bench) -> None:
    b, arrived = make_bench(), []
    b.right.slow_s = SLOW_S
    started = time.monotonic()
    result = b.link.send_payload(payload(), on_received=lambda: arrived.append(time.monotonic() - started))
    assert result.ok and result.status == "applied" and time.monotonic() - started >= SLOW_S
    assert len(arrived) == 1 and arrived[0] < 0.6
    assert b.right.added == ["2.5"] and len(b.right.got) == 1


def test_slow_mismatch_is_the_answer_and_not_a_missing_cable(make_bench) -> None:
    b = make_bench()
    b.right.slow_s, b.right.ris_pid = SLOW_S, OTHER
    result = b.link.send_payload(payload())
    assert (result.status, result.ris_pid, result.fallback_needed) == ("mismatch", OTHER, False)


def test_nobody_there_means_that_nothing_was_sent(make_bench) -> None:
    b = make_bench()
    assert b.link.send_payload(payload("1")).ok  # the port is known now
    real = b.manager._handle_line
    b.manager._handle_line = lambda rp, line: None if '"ping"' in line else real(rp, line)
    result = b.link.send_payload(payload("2"))
    assert (result.status, result.fallback_needed) == ("offline", True)
    assert b.right.added == ["1"]


def test_no_answer_after_sending_is_not_offline(make_bench) -> None:
    b = make_bench(ack_timeout_s=0.2)
    b.lose("payload_received", "ack")
    text = payload()
    result = b.link.send_payload(text)
    assert (result.status, result.fallback_needed) == ("unconfirmed", False)
    # The same id again is safe and tells what became of it
    b.lose()
    assert b.link.send_payload(text).ok and b.right.added == ["2.5"]


def test_outcome_that_takes_too_long_is_open_and_is_told_later(make_bench) -> None:
    b, told = make_bench(result_timeout_s=0.1), []
    b.right.slow_s = 0.5
    text = payload()
    assert b.link.send_payload(text).status == "pending"
    b.link.follow_payload(payload_id(text), lambda state: told.append(state.status))
    assert wait_for(lambda: told and told[-1] == "applied") and set(told[:-1]) == {"processing"}
    assert wait_for(lambda: b.link._channel is None)  # not listening: the port is free again
    assert b.right.added == ["2.5"]


def test_what_the_physician_does_with_a_mismatch_later_is_told(make_bench) -> None:
    b, told = make_bench(), []
    b.right.ris_pid = OTHER
    text = payload()
    assert b.link.send_payload(text).status == "mismatch"
    b.link.follow_payload(payload_id(text), lambda state: told.append(state.status))
    assert wait_for(lambda: told == ["mismatch"] * len(told) and told)
    b.right.ris_pid = PID
    b.right.apply(text)  # 重新同步 RIS 並套用
    assert wait_for(lambda: told[-1] == "applied")


def test_follower_finds_the_right_pc_again_and_can_be_stopped(make_bench) -> None:
    b, told = make_bench(), []
    b.right.ris_pid = OTHER
    text = payload()
    b.link.send_payload(text)
    stop = b.link.follow_payload(payload_id(text), lambda state: told.append(state.status))
    assert wait_for(lambda: told)
    b.bus.unplug("COM5", "COM6")
    b.bus.connect("COM7", "COM8")
    time.sleep(0.2)
    told.clear()
    assert wait_for(lambda: told)
    stop()
    assert wait_for(lambda: b.link._channel is None)
    told.clear()
    time.sleep(0.2)
    assert told == []


def test_waiting_for_a_slow_right_pc_holds_up_nothing_else(make_bench) -> None:
    b = make_bench()
    b.right.slow_s = 0.8
    results = []
    sender = threading.Thread(target=lambda: results.append(b.link.send_payload(payload())))
    sender.start()
    assert wait_for(lambda: b.right.got)
    started = time.monotonic()
    assert b.link.test_connection().ok and time.monotonic() - started < 0.4
    b.link.start_listening(lambda _packet: "accepted")
    assert wait_for(b.manager.listening_ports)
    b.link.stop_listening()  # does not close the port under the report
    sender.join()
    assert results[0].ok


def test_changed_findings_are_not_added_next_to_the_ones_before(make_bench) -> None:
    b = make_bench(ack_timeout_s=0.2)
    first, second = payload("1"), payload("1", "2")
    b.right.apply(first)
    assert b.link.send_payload(second, previous=payload_id(first)).status == "previous_applied"
    b.right.states[payload_id(first)] = "mismatch"
    assert b.link.send_payload(second, previous=payload_id(first)).ok
    b.lose("payload_state")
    assert b.link.send_payload(payload("3"), previous=payload_id(first)).status == "previous_unknown"
    assert b.right.got == [payload_id(second)]


# ---------------------------------------------------------------- one side is an older version


def test_older_right_pc_has_the_time_it_takes(make_bench) -> None:
    b = make_bench()
    b.older_right_pc()
    b.right.slow_s = SLOW_S
    assert b.link.send_payload(payload()).status == "applied"
    b.right.ris_pid = OTHER
    assert b.link.send_payload(payload("3")).status == "mismatch"


def test_older_right_pc_that_gave_up_may_still_add_them(make_bench) -> None:
    b = make_bench()
    b.older_right_pc()
    b.manager._on_payload = lambda *_a: {"status": "error", "message": "右機處理逾時"}
    assert b.link.send_payload(payload()).status == "unconfirmed"


def test_older_workstation_gets_the_answer_it_knows(make_bench) -> None:
    b = make_bench()
    port = b.bus.make_factory("left")("COM5")
    text = payload()
    try:
        port.write_line(encode_frame({"mammo_serial": 1, "type": "payload", "id": payload_id(text), "payload": text}))
        lines = [serial_link.decode_frame(port.read_line(2.0)) for _ in range(2)]
    finally:
        port.close()
    assert [m["type"] for m in lines] == ["payload_received", "ack"]
    assert lines[1] == {"mammo_serial": 1, "type": "ack", "id": payload_id(text), "status": "applied",
                        "risPid": PID, "message": ""}


# ---------------------------------------------------------------- the workstation's window


class Window:
    def __init__(self, bench: Bench, cfg: dict, monkeypatch) -> None:
        self.bench, self.cfg = bench, cfg
        self.copied: list[str] = []
        self.said: list[tuple[str, bool]] = []
        self.questions: list[str] = []
        self.answer = QMessageBox.StandardButton.No
        monkeypatch.setattr("workstation.ui_popup.set_clipboard_text", self.copied.append)
        monkeypatch.setattr("workstation.ui_popup.grab_monitor_at", lambda *_a: None)
        monkeypatch.setattr(PopupWindow, "_ocr_worker", lambda *_a: None)

        def question(_parent, _title, text, *_a):
            self.questions.append(text)
            return self.answer

        monkeypatch.setattr(QMessageBox, "question", question)
        self.popup = PopupWindow(
            config_getter=lambda: cfg, on_open_settings=lambda: None, serial_sender=bench.link,
            notify=lambda text, warning: self.said.append((text, warning)))
        self.capture()

    def capture(self, pid: str = PID) -> None:
        self.popup.hide()
        self.popup.trigger_at_cursor(10, 10)
        self.popup._apply_capture_result(self.popup._capture_seq, CaptureResult(
            side="Rt", side_source="R-CC", study_date="2026-12-17", pid_candidates=[pid]))

    def fill(self, distance: str = "2.5") -> None:
        self.popup.switch_tab("arch")
        self.popup._groups["side"].set("Rt")
        self.popup._groups["quadrant"].set(["UOQ"])
        self.popup._groups["depth"].set("middle third")
        self.popup._dist_field.setText(distance)

    def stage(self, distance: str) -> None:
        self.fill(distance)
        self.popup._add_to_queue()

    def send(self) -> float:
        started = time.monotonic()
        self.popup._send_to_clipboard()
        return time.monotonic() - started

    @property
    def staged(self) -> list[str]:
        return [f["distance"] for f in self.popup._queue]

    @property
    def status(self) -> str:
        return self.popup._status_lbl.text()

    @property
    def error(self) -> str:
        return "" if self.popup._error_banner.isHidden() else self.popup._error_banner._text_lbl.text()

    def done(self) -> bool:
        return wait_for(lambda: not self.popup._sending)


@pytest.fixture
def make_window(make_bench, monkeypatch, tmp_path, qapp):
    made = []

    def make(transport: str, **options) -> Window:
        cfg = {**load_config(tmp_path / "missing.json"), "transport": transport}
        made.append(Window(make_bench(**options), cfg, monkeypatch))
        return made[-1]

    yield make
    for window in made:
        window.popup._forget_batch()
        window.popup.close()
    qapp.processEvents()


BOTH = pytest.mark.parametrize("transport", ["serial_then_clipboard", "serial"])


@BOTH
def test_slow_right_pc_is_waited_for_without_blocking_the_window(make_window, transport) -> None:
    w = make_window(transport)
    w.bench.right.slow_s = SLOW_S
    w.fill()
    assert w.send() < 0.6 and w.popup._sending
    assert w.staged == ["2.5"]  # kept until it is certain
    assert wait_for(lambda: "已收到" in w.status)
    w.send()  # impatient
    assert "請稍候" in w.status
    assert w.done() and "已透過序列線" in w.status and w.error == ""
    assert w.staged == [] and w.copied == [] and w.bench.right.added == ["2.5"] and len(w.bench.right.got) == 1


@BOTH
def test_slow_mismatch_keeps_the_findings_until_the_right_pc_has_applied_them(make_window, transport) -> None:
    w = make_window(transport)
    right = w.bench.right
    right.slow_s, right.ris_pid = 0.5, OTHER
    w.stage("1")
    w.fill("2")
    w.send()
    assert w.done() and OTHER in w.error and "已攔截" in w.status
    assert w.staged == ["1", "2"] and w.copied == [] and right.added == []
    right.ris_pid = PID
    right.apply(right.held[right.got[0]])  # 重新同步 RIS 並套用
    assert wait_for(lambda: not w.staged)
    assert "右機已套用" in w.status and w.error == "" and right.added == ["1", "2"]


@BOTH
def test_sent_again_unchanged_it_is_added_once(make_window, transport) -> None:
    w = make_window(transport, ack_timeout_s=0.4, follow_every_s=30.0)
    w.bench.lose("payload_received", "ack")  # the right PC applies them, but nobody hears of it
    w.fill()
    w.send()
    assert w.done() and "未確認" in w.status and "不會重複" in w.error and w.staged == ["2.5"]
    fallback = [decode_payload_meta(text)["id"] for text in w.copied]
    assert fallback == ([w.bench.right.got[0]] if transport == "serial_then_clipboard" else [])
    w.bench.lose()
    w.send()
    assert w.done() and w.staged == [] and w.questions == []
    assert w.bench.right.added == ["2.5"] and w.bench.right.got == [w.bench.right.got[0]] * 2


def test_lost_answer_is_asked_for_without_the_user(make_window) -> None:
    w = make_window("serial", ack_timeout_s=0.4)
    w.bench.lose("payload_received", "ack")
    w.fill()
    w.send()
    assert w.done() and wait_for(lambda: not w.staged) and "右機已套用" in w.status


def test_changed_findings_get_a_new_id_and_are_not_added_to_the_ones_before(make_window) -> None:
    w = make_window("serial", ack_timeout_s=0.4, follow_every_s=30.0)
    w.bench.lose("payload_received", "ack")
    w.stage("1")
    w.send()
    assert w.done() and w.staged == ["1"]
    w.bench.lose()
    w.stage("2")
    w.send()  # the right PC has "1" already and says so
    assert w.done() and w.staged == ["2"] and "已在右機套用" in w.error
    w.send()
    assert w.done() and w.bench.right.added == ["1", "2"] and len(set(w.bench.right.got)) == 2
    assert w.questions == []


@pytest.mark.parametrize("sure", [False, True])
def test_older_right_pc_that_cannot_tell_makes_the_user_look(make_window, sure) -> None:
    w = make_window("serial", ack_timeout_s=0.4)
    w.bench.older_right_pc()
    w.bench.right.slow_s = 0.6
    w.stage("1")
    w.send()
    assert w.done() and "未確認" in w.status
    w.bench.right.slow_s = 0.0
    w.stage("2")
    w.answer = QMessageBox.StandardButton.Yes if sure else QMessageBox.StandardButton.No
    w.send()
    assert w.done() and wait_for(lambda: len(w.questions) == 1 and not w.popup._sending)
    assert len(w.bench.right.got) == 1 + sure and w.staged == ([] if sure else ["1", "2"])


def test_corrected_chart_number_after_a_mismatch_is_new_and_needs_no_question(make_window) -> None:
    w = make_window("serial")
    w.capture(OTHER)
    w.fill()
    w.send()
    assert w.done() and "已攔截" in w.status and w.staged == []  # still in the fields
    w.popup._select_pid(PID)
    w.send()
    assert w.done() and w.bench.right.added == ["2.5"] and w.questions == []
    assert len(set(w.bench.right.got)) == 2 and not w.popup._has_any_current_input()


def test_dropped_on_the_right_pc_they_stay_staged(make_window) -> None:
    w = make_window("serial")
    w.bench.right.ris_pid = OTHER
    w.stage("1")
    w.send()
    assert w.done()
    w.bench.right.states[w.bench.right.got[0]] = "dropped"
    assert wait_for(lambda: "略過" in w.error) and w.staged == ["1"]
    w.bench.right.ris_pid = PID
    w.send()
    assert w.done() and w.bench.right.added == ["1"] and w.questions == [] and len(set(w.bench.right.got)) == 2


def test_next_patient_while_waiting_keeps_both_apart(make_window) -> None:
    w = make_window("serial")
    w.bench.right.slow_s = 0.6
    w.fill("1")
    w.send()
    w.capture(OTHER)
    w.fill("7")
    assert w.done() and w.staged == [] and w.popup._dist_field.text() == "7"
    w.bench.right.slow_s = 0.0
    w.bench.right.ris_pid = OTHER
    w.send()
    assert w.done() and w.bench.right.added == ["1", "7"]


def test_outcome_is_told_when_the_window_was_closed_meanwhile(make_window) -> None:
    w = make_window("serial")
    w.bench.right.slow_s, w.bench.right.ris_pid = 0.5, OTHER
    w.fill()
    w.send()
    w.popup.hide()
    assert w.popup.has_staged_findings  # no image is opened for the next patient meanwhile
    assert w.done() and w.said and w.said[0][1] and PID not in w.said[0][0] and OTHER not in w.said[0][0]
    assert w.popup.has_staged_findings


def test_cleared_findings_are_new_when_entered_again(make_window) -> None:
    w = make_window("serial")
    w.bench.right.ris_pid = OTHER
    w.stage("1")
    w.send()
    assert w.done()
    w.popup._clear_queue()
    w.stage("1")
    w.send()
    assert w.done() and len(set(w.bench.right.got)) == 2


def test_without_a_cable_the_clipboard_is_used_and_serial_only_keeps_the_id(make_window) -> None:
    w = make_window("serial")
    w.bench.bus.unplug("COM5", "COM6")
    w.stage("1")
    w.send()
    assert w.done() and "未連線" in w.status and w.staged == ["1"] and w.copied == []
    first = w.popup._batch.payload_id
    w.cfg["transport"] = "serial_then_clipboard"
    w.send()
    assert w.done() and w.staged == [] and [payload_id(t) for t in w.copied] == [first]
    assert "未偵測到序列線" in w.status


def test_content_leaves_out_nothing_but_the_id() -> None:
    first = payload("1")
    time.sleep(0.002)
    again = payload("1")
    assert payload_id(first) != payload_id(again) and payload_content(first) == payload_content(again)
    assert payload_content(first) != payload_content(payload("1", pid=OTHER)) != payload_content(payload("2", pid=OTHER))


# ---------------------------------------------------------------- the right PC's side


class _Bridge(QObject):
    payloadReceived = Signal(str, str, object)


@pytest.fixture
def right_pc(tmp_path, monkeypatch, qapp):
    monkeypatch.setattr("bridge.prior_sync.configured_folder", lambda: None)
    ctrl = RightPcController.__new__(RightPcController)
    ctrl.config = dict(rp_config.DEFAULT_CONFIG)
    ctrl.ris = {"ok": True, "patientId": PID, "accessionNo": "MG-1", "demographicsComplete": True}
    ctrl.window = RightPcMainWindow(
        config_getter=lambda: ctrl.config, stats_store=StatsStore(tmp_path / "stats.db"),
        ris_demographics_reader=lambda: dict(ctrl.ris))
    ctrl.window.position_and_show = lambda: None
    ctrl._last_payload_key = ""
    ctrl._benign_dialog = None
    ctrl._ui_bridge = _Bridge()
    ctrl._ui_bridge.payloadReceived.connect(ctrl._handle_serial_payload_ui)
    yield ctrl
    ctrl._closing = True
    ctrl.window.close()
    qapp.processEvents()


def by_com(ctrl, text: str) -> str:
    box = {"done": threading.Event(), "result": None}
    ctrl._handle_serial_payload_ui("COM6", text, box)
    return box["result"]["status"]


def cards(ctrl) -> int:
    return len(ctrl.window.all_finding_cards())


def test_right_pc_adds_an_id_once_whatever_came_in_between_and_by_which_route(right_pc) -> None:
    a, b = payload("1"), payload("2")
    b = b.replace(payload_id(b), "77")
    assert [by_com(right_pc, a), by_com(right_pc, b), by_com(right_pc, a)] == ["applied"] * 3 and cards(right_pc) == 2
    right_pc._take_clipboard_text(a)
    right_pc._take_clipboard_text(b)
    assert cards(right_pc) == 2


def test_mismatch_by_clipboard_is_not_reported_as_applied_by_com(right_pc) -> None:
    text = payload(pid=OTHER)
    right_pc._take_clipboard_text(text)
    assert by_com(right_pc, text) == "mismatch" and cards(right_pc) == 0
    assert right_pc._payload_state(payload_id(text))["status"] == "mismatch"


@pytest.mark.parametrize(("button", "state"), [
    ("_resync_and_apply_pending", "applied"), ("_force_apply_pending", "applied"), ("_clear_pending_payload", "dropped"),
])
def test_right_pc_tells_what_the_physician_did_with_a_mismatch(right_pc, button, state) -> None:
    text = payload(pid=OTHER)
    rid = payload_id(text)
    assert right_pc._payload_state(rid)["status"] == "unknown"
    by_com(right_pc, text)
    right_pc.ris["patientId"] = OTHER
    getattr(right_pc.window, button)()
    assert right_pc._payload_state(rid)["status"] == state and cards(right_pc) == (state == "applied")
    # Dropped by mistake, it can be sent once more; applied it stays one
    assert by_com(right_pc, text) == "applied" and cards(right_pc) == 1


def test_newer_findings_take_the_place_of_the_ones_held_back(right_pc) -> None:
    held, corrected = payload(pid=OTHER), payload("2")
    held = held.replace(payload_id(held), "77")
    by_com(right_pc, held)
    assert by_com(right_pc, held) == "mismatch" and right_pc._payload_state("77")["status"] == "mismatch"
    assert by_com(right_pc, corrected) == "applied" and cards(right_pc) == 1
    assert right_pc._payload_state("77")["status"] == "dropped" and right_pc.window._pending_payload is None


@BOTH
@pytest.mark.parametrize("same_patient", [True, False])
def test_from_window_to_window_when_the_right_pc_is_busy_for_longer_than_a_second(
        right_pc, make_bench, monkeypatch, tmp_path, transport, same_patient) -> None:
    """The real windows on both ends, and nobody handles the message on the right PC for SLOW_S."""
    bench = make_bench()
    waited = []

    def busy(port: str, text: str) -> dict:
        time.sleep(SLOW_S)
        waited.append(port)
        return right_pc._on_serial_payload_bg(port, text)

    bench.manager._on_payload, bench.manager._payload_state = busy, right_pc._payload_state
    cfg = {**load_config(tmp_path / "missing.json"), "transport": transport}
    w = Window(bench, cfg, monkeypatch)
    try:
        if not same_patient:
            right_pc.ris["patientId"] = OTHER
        w.fill()
        w.send()
        assert w.done() and waited == ["COM6"] and w.copied == []
        assert cards(right_pc) == same_patient and w.staged == ([] if same_patient else ["2.5"])
        if not same_patient:
            right_pc.ris["patientId"] = PID
            right_pc.window._resync_and_apply_pending()
            assert wait_for(lambda: not w.staged) and cards(right_pc) == 1
    finally:
        w.popup._forget_batch()
        w.popup.close()


def test_right_pc_gives_up_waiting_only_when_it_is_closing(right_pc) -> None:
    results = []
    right_pc._ui_bridge = SimpleNamespace(payloadReceived=SimpleNamespace(emit=lambda *_a: None))
    worker = threading.Thread(target=lambda: results.append(right_pc._on_serial_payload_bg("COM6", payload())))
    worker.start()
    worker.join(3.3)
    assert worker.is_alive() and results == []
    right_pc._closing = True
    worker.join(1.0)
    assert results[0]["status"] == "error" and "結束" in results[0]["message"]
