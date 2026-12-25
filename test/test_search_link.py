"""Search messages over the shared COM link and the clipboard, up to the workstation's receiver."""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from test_serial_link import MockSerialBus

from workstation import search_packet, search_receiver, serial_link
from workstation.local_search import SearchOutcome
from workstation.schema import encode_payload
from workstation.search_packet import (
    PacketError, SearchRequest, could_be_new, decode_request, encode_request, origin_of, request_id_of,
)
from workstation.search_receiver import SearchReceiver
from workstation.serial_link import SerialReceiverManager, WorkstationComLink

REPORT = encode_payload(
    [{"type": "mass", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "4.5", "size": "1.2",
      "shape": "oval", "margin": "spiculated", "density": "high density"}],
    study_date="2026-12-15",
    pid_candidates=["0012345"],
)


def new_request(accession: str = "123456789001") -> SearchRequest:
    return SearchRequest.create("0012345", accession, "2026-12-17")


def wait_for(condition, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


# ---------------------------------------------------------------- message format


def test_packet_is_the_trials_format() -> None:
    request = SearchRequest("0" * 32, "0012345", "123456789001", "2026-12-17")
    now = search_packet.utc_ticks()
    text = encode_request(request, now)
    assert text == f"MAMMO_SEARCH_V1:{'0' * 32}|{now}|0012345|123456789001|2026-12-17"
    assert decode_request(text) == request and request_id_of(text) == "0" * 32


def test_ticks_are_dotnet_utc_ticks(monkeypatch) -> None:
    monkeypatch.setattr(search_packet.time, "time_ns", lambda: 1_797_465_600_000_000_000)  # 2026-12-17 00:00 UTC
    assert search_packet.utc_ticks() == 639_330_624_000_000_000


def test_reencoding_keeps_the_id_and_renews_the_time() -> None:
    request = new_request()
    assert encode_request(request, 5) != encode_request(request, 6)
    assert request_id_of(encode_request(request, 5)) == request_id_of(encode_request(request, 6)) == request.request_id


@pytest.mark.parametrize(
    "change",
    [
        lambda f: f[:4], lambda f: f + ["x"], lambda f: ["Z" * 32] + f[1:], lambda f: [f[0], "-5"] + f[2:],
        lambda f: f[:2] + ["12 34"] + f[3:], lambda f: f[:2] + [""] + f[3:], lambda f: f[:4] + ["2026-02-30"],
        lambda f: f[:4] + ["2026/12/17"], lambda f: f[:3] + ["A" * 41] + f[4:], lambda f: f[:4] + [f[4] + "\n"],
    ],
)
def test_malformed_packets_are_refused(change) -> None:
    prefix, _, body = encode_request(new_request()).partition(":")
    with pytest.raises(PacketError):
        decode_request(prefix + ":" + "|".join(change(body.split("|"))))


def test_what_a_stamp_alone_can_tell() -> None:
    """Ahead by more than the clocks may differ, or too old even if they differ by that much."""
    assert all(could_be_new(s) for s in (-900.0, -599.0, 0.0, 599.0, 959.0))
    assert not any(could_be_new(s) for s in (-901.0, 961.0, 3600.0))


# ---------------------------------------------------------------- receiver


class Clip:
    def __init__(self) -> None:
        self.text, self.seq, self.busy = "", 1, False

    def put(self, text: str) -> None:
        self.text, self.seq = text, self.seq + 1

    def read(self) -> str:
        if self.busy:
            raise OSError("busy")
        return self.text


class Bench:
    """A receiver whose searches run when the test says so."""

    def __init__(self) -> None:
        self.clip = Clip()
        self.ran: list[SearchRequest] = []
        self.events = []
        self.jobs = []
        self.during = lambda superseded: None
        self.outcome = SearchOutcome("opened", "ok")
        self.now = 1000.0
        self.receiver = SearchReceiver(
            self._run, self.events.append, read_clipboard=self.clip.read, read_sequence=lambda: self.clip.seq,
            spawn=self.jobs.append, clock=lambda: self.now,
        )
        self.receiver.start()

    def _run(self, request, superseded):
        self.ran.append(request)
        self.during(superseded)
        return self.outcome

    def work(self) -> None:
        while self.jobs:
            self.jobs.pop(0)()


def test_same_request_by_com_and_clipboard_is_searched_once() -> None:
    bench, packet = Bench(), encode_request(new_request())
    assert bench.receiver.submit(packet) == "accepted"
    bench.clip.put(packet)
    bench.receiver.poll_clipboard()
    assert bench.receiver.submit(packet) == "duplicate"
    bench.work()
    assert len(bench.ran) == 1

    other = encode_request(new_request())
    bench.clip.put(other)
    bench.receiver.poll_clipboard()
    assert bench.receiver.submit(other) == "duplicate"
    bench.work()
    assert len(bench.ran) == 2


def test_paused_busy_and_disabled_replies_do_not_use_up_the_id() -> None:
    bench, packet = Bench(), encode_request(new_request())
    bench.receiver.set_paused(True)
    assert bench.receiver.submit(packet) == "paused"
    bench.receiver.set_paused(False)
    bench.receiver.set_blocked(True)
    assert bench.receiver.submit(packet) == "busy"
    bench.receiver.set_blocked(False)
    bench.receiver.stop()
    assert bench.receiver.submit(packet) == "disabled"
    bench.receiver.start()
    assert bench.receiver.submit(packet) == "accepted"


def test_clipboard_request_waits_behind_the_report_window() -> None:
    bench = Bench()
    bench.receiver.set_blocked(True)
    bench.clip.put(encode_request(new_request()))
    bench.receiver.poll_clipboard()
    assert not bench.jobs
    bench.receiver.set_blocked(False)
    bench.receiver.poll_clipboard()
    assert len(bench.jobs) == 1


def test_old_clipboard_contents_are_not_searched_at_start_or_after_calibration() -> None:
    bench = Bench()
    bench.receiver.set_paused(True)
    bench.clip.put(encode_request(new_request()))
    bench.receiver.poll_clipboard()
    bench.receiver.set_paused(False)
    bench.receiver.poll_clipboard()
    bench.receiver.stop()
    bench.clip.put(encode_request(new_request()))
    bench.receiver.start()
    bench.receiver.poll_clipboard()
    assert not bench.jobs


def test_busy_clipboard_is_read_again_and_other_text_ignored() -> None:
    bench = Bench()
    bench.clip.put("some copied text")
    bench.receiver.poll_clipboard()
    assert not bench.jobs and not bench.events
    bench.clip.put(encode_request(new_request()))
    bench.clip.busy = True
    bench.receiver.poll_clipboard()
    bench.clip.busy = False
    bench.receiver.poll_clipboard()
    assert len(bench.jobs) == 1


def test_newest_request_replaces_the_running_and_the_waiting_one() -> None:
    bench = Bench()
    first, second, third = (new_request(a) for a in ("1", "2", "3"))
    seen = []

    def during(superseded) -> None:
        if len(bench.ran) == 1:
            seen.append(superseded())
            assert bench.receiver.submit(encode_request(second)) == "accepted"
            assert bench.receiver.submit(encode_request(third)) == "accepted"
        seen.append(superseded())

    bench.during = during
    bench.receiver.submit(encode_request(first))
    bench.work()
    assert [r.accession for r in bench.ran] == ["1", "3"]
    assert seen == [False, True, False]


@pytest.mark.parametrize("first_route", ["com", "clipboard"])
def test_older_order_arriving_late_never_replaces_the_newer_one(first_route) -> None:
    """A was written to the clipboard and not read yet; B came by COM first."""
    bench = Bench()
    late, newer = encode_request(new_request("1")), encode_request(new_request("2"))

    def during(_superseded) -> None:
        bench.clip.put(late)
        bench.receiver.poll_clipboard()
        assert bench.receiver.submit(late) == "stale"

    bench.during = during
    if first_route == "com":
        assert bench.receiver.submit(newer) == "accepted"
    else:
        bench.clip.put(newer)
        bench.receiver.poll_clipboard()
    bench.work()
    bench.clip.put(late)  # and also not once the newer search is over
    bench.receiver.poll_clipboard()
    bench.work()
    assert [r.accession for r in bench.ran] == ["2"]


def test_newer_order_refused_as_busy_still_outdates_the_older_one() -> None:
    bench = Bench()
    late, newer = encode_request(new_request("1")), encode_request(new_request("2"))
    bench.receiver.set_blocked(True)
    bench.clip.put(late)
    assert bench.receiver.submit(newer) == "busy"
    bench.receiver.set_blocked(False)
    bench.receiver.poll_clipboard()
    assert not bench.jobs and bench.receiver.submit(newer) == "accepted"


def test_request_arriving_as_a_search_ends_does_not_start_a_second_worker() -> None:
    bench = Bench()

    def on_event(event) -> None:
        if event.kind == "finished" and event.request.accession == "1":
            assert bench.receiver.submit(encode_request(new_request("2"))) == "accepted"

    bench.receiver._notify = on_event
    bench.receiver.submit(encode_request(new_request("1")))
    bench.jobs.pop(0)()
    assert not bench.jobs and [r.accession for r in bench.ran] == ["1", "2"]
    assert not bench.receiver.searching
    assert bench.receiver.submit(encode_request(new_request("3"))) == "accepted" and len(bench.jobs) == 1


def test_searches_never_overlap_under_load() -> None:
    active, most, ran = [0], [0], []
    lock = threading.Lock()

    def run(request, _superseded) -> SearchOutcome:
        with lock:
            active[0] += 1
            most[0] = max(most[0], active[0])
        time.sleep(0.0005)
        with lock:
            active[0] -= 1
        ran.append(request.accession)
        return SearchOutcome("opened", "ok")

    receiver = SearchReceiver(run, lambda _e: None, read_clipboard=lambda: "", read_sequence=lambda: 1)
    receiver.start()
    for i in range(400):
        assert receiver.submit(encode_request(new_request(str(i)))) == "accepted"
        time.sleep(0.0003 * (i % 4))
    assert wait_for(lambda: not receiver.searching) and most == [1] and ran[-1] == "399"


@pytest.mark.parametrize(
    "interrupt",
    [
        lambda r: (r.stop(), r.start()), lambda r: (r.set_paused(True), r.set_paused(False)),
        lambda r: (r.set_blocked(True), r.set_blocked(False)),
    ],
    ids=["off and on", "paused", "report window"],
)
def test_interrupted_search_stays_cancelled_when_receiving_is_on_again(interrupt) -> None:
    bench, seen = Bench(), []

    def during(superseded) -> None:
        seen.append(superseded())
        if len(bench.ran) == 1:
            interrupt(bench.receiver)
            seen.append(superseded())

    bench.during = during
    bench.receiver.submit(encode_request(new_request("1")))
    bench.work()
    assert bench.receiver.submit(encode_request(new_request("2"))) == "accepted"
    bench.work()
    assert seen == [False, True, False]


def test_cancel_stops_the_running_or_waiting_search_and_a_late_copy() -> None:
    bench, seen = Bench(), []
    first, second, third = (new_request(a) for a in "123")

    def during(superseded) -> None:
        if len(bench.ran) == 1:
            assert bench.receiver.cancel(first.request_id) == "cancelled"
            seen.append(superseded())
            assert bench.receiver.submit(encode_request(second)) == "accepted"
            assert bench.receiver.cancel(second.request_id) == "cancelled"

    bench.during = during
    bench.receiver.submit(encode_request(first))
    bench.work()
    assert seen == [True] and [r.accession for r in bench.ran] == ["1"]
    # Never arrived by COM; its copy is still on the clipboard
    assert bench.receiver.cancel(third.request_id) == "not_received"
    bench.clip.put(encode_request(third))
    bench.receiver.poll_clipboard()
    assert not bench.jobs


def test_cancel_after_the_search_is_too_late_and_leaves_other_searches_alone() -> None:
    bench, seen = Bench(), []
    first, second = new_request("1"), new_request("2")
    bench.receiver.submit(encode_request(first))
    bench.work()

    def during(superseded) -> None:
        assert bench.receiver.cancel(first.request_id) == "finished"
        seen.append(superseded())

    bench.during = during
    bench.receiver.submit(encode_request(second))
    bench.work()
    assert seen == [False]


def test_older_order_arriving_after_receiving_was_off_and_on_again_is_stale() -> None:
    bench = Bench()
    late, newer = encode_request(new_request("1")), encode_request(new_request("2"))
    assert bench.receiver.submit(newer) == "accepted"
    bench.work()
    bench.receiver.stop()
    bench.receiver.start()
    assert bench.receiver.submit(late) == "stale"
    bench.clip.put(late)
    bench.receiver.poll_clipboard()
    assert not bench.jobs and bench.receiver.submit(encode_request(new_request("3"))) == "accepted"


def test_clock_set_back_by_an_hour_does_not_refuse_every_later_order(monkeypatch) -> None:
    clock = [1_797_465_600_000_000_000]
    monkeypatch.setattr(search_packet.time, "time_ns", lambda: clock[0])
    bench = Bench()
    assert bench.receiver.submit(encode_request(new_request("1"))) == "accepted"
    bench.work()
    clock[0] -= 3600 * 1_000_000_000
    assert bench.receiver.submit(encode_request(new_request("2"))) == "accepted"


def test_cancel_after_the_click_on_the_patient_is_not_reported_as_cancelled() -> None:
    """The images are open or about to be; the right PC must not send the same order again."""
    bench, request, answers = Bench(), new_request("1"), []

    def during(control) -> None:
        assert control.begin_opening()
        answers.append(bench.receiver.cancel(request.request_id))
        assert control()  # between the two clicks this still stops the second

    bench.during = during
    bench.receiver.submit(encode_request(request))
    bench.work()
    assert answers == ["opening"] and bench.receiver.cancel(request.request_id) == "finished"


def test_a_search_reported_as_cancelled_can_no_longer_click() -> None:
    bench, request, clicked = Bench(), new_request("1"), []

    def during(control) -> None:
        assert bench.receiver.cancel(request.request_id) == "cancelled"
        clicked.append(control.begin_opening())

    bench.during = during
    bench.outcome = SearchOutcome("superseded", "x")
    bench.receiver.submit(encode_request(request))
    bench.work()
    assert clicked == [False] and bench.receiver.cancel(request.request_id) == "cancelled"


@pytest.mark.parametrize("interrupt", ["set_blocked", "set_paused"])
def test_requests_dropped_by_the_report_window_were_never_searched(interrupt) -> None:
    bench, first, second = Bench(), new_request("1"), new_request("2")

    def during(_control) -> None:
        bench.receiver.submit(encode_request(second))
        getattr(bench.receiver, interrupt)(True)

    bench.during, bench.outcome = during, SearchOutcome("superseded", "x")
    bench.receiver.submit(encode_request(first))
    bench.work()
    assert [r.accession for r in bench.ran] == ["1"]
    # M06: not "duplicate", which the right PC would show as accepted
    assert [bench.receiver.submit(encode_request(r)) for r in (first, second)] == ["cancelled", "cancelled"]
    assert [bench.receiver.cancel(r.request_id) for r in (first, second)] == ["cancelled", "cancelled"]


def test_a_search_being_called_off_does_not_count_as_accepted_any_more() -> None:
    bench, request, answers = Bench(), new_request("1"), []

    def during(control) -> None:
        bench.receiver.set_blocked(True)  # the report window; the search has not noticed yet
        answers.append(bench.receiver.submit(encode_request(request)))
        answers.append(control.begin_opening())

    bench.during, bench.outcome = during, SearchOutcome("superseded", "x")
    bench.receiver.submit(encode_request(request))
    bench.work()
    assert answers == ["cancelled", False]


def test_a_forgotten_request_is_not_reported_as_never_received(monkeypatch) -> None:
    monkeypatch.setattr(search_receiver, "_REMEMBERED_IDS", 3)
    bench, first = Bench(), new_request("0")
    bench.receiver.submit(encode_request(first))
    bench.work()
    for accession in "123":
        bench.receiver.submit(encode_request(new_request(accession)))
        bench.work()
    for request in (first, new_request("9")):
        # P06: being refused from now on does not tell what became of it earlier
        assert [bench.receiver.cancel(request.request_id) for _ in range(3)] == ["unknown"] * 3
        assert bench.receiver.submit(encode_request(request)) == "unknown"
    assert not bench.jobs


def test_forgotten_text_that_is_skipped_on_the_clipboard_stays_unknown(monkeypatch) -> None:
    monkeypatch.setattr(search_receiver, "_REMEMBERED_IDS", 2)
    bench, first = Bench(), new_request("0")
    for request in (first, new_request("1"), new_request("2")):
        bench.receiver.submit(encode_request(request))
        bench.work()
    bench.clip.put(encode_request(first))
    bench.receiver.set_paused(True)
    bench.receiver.set_paused(False)
    assert [bench.receiver.cancel(first.request_id) for _ in range(2)] == ["unknown"] * 2


# ---------------------------------------------------------------- the age of a request


@pytest.mark.parametrize("waited, searched", [(59.0, True), (61.0, False)])
def test_text_that_waited_too_long_behind_the_report_window_is_not_searched_for(waited, searched) -> None:
    """P05: the right PC could not take it back; RIS may show another patient by now."""
    bench, request = Bench(), new_request()
    bench.receiver.set_blocked(True)
    bench.clip.put(encode_request(request))
    bench.receiver.poll_clipboard()
    bench.now += waited
    bench.receiver.poll_clipboard()
    assert not bench.jobs
    bench.receiver.set_blocked(False)
    bench.receiver.poll_clipboard()
    bench.receiver.poll_clipboard()
    assert len(bench.jobs) == int(searched)
    rejected = [e.message for e in bench.events if e.kind == "rejected"]
    assert len(rejected) == int(not searched) and all("逾時" in text for text in rejected)
    if not searched:
        assert bench.receiver.submit(encode_request(request)) == "cancelled"  # not by the other route either


@pytest.mark.parametrize("clock", [0, -420, 420])
@pytest.mark.parametrize("late, searched", [(5.0, True), (61.0, False)])
def test_text_that_a_shared_clipboard_delivers_late_is_recognised_by_its_stamp(clock, late, searched) -> None:
    """However the clocks differ: COM has shown by how much."""
    bench, request = Bench(), new_request()
    bench.receiver.set_blocked(True)
    text = encode_request(request, search_packet.utc_ticks() + clock * 10_000_000)
    assert bench.receiver.submit(text) == "busy"
    bench.receiver.set_blocked(False)
    bench.now += late
    bench.clip.put(text)
    bench.receiver.poll_clipboard()
    assert len(bench.jobs) == int(searched)


def stamped(request: SearchRequest, seconds_ago: float) -> str:
    return encode_request(request, search_packet.utc_ticks() - round(seconds_ago * 10_000_000))


@pytest.mark.parametrize("route", ["com", "clipboard"])
@pytest.mark.parametrize("told", [True, False], ids=["by the pong", "by an earlier search"])
@pytest.mark.parametrize("late, searched", [(59.0, True), (61.0, False), (599.0, False)])
def test_message_that_was_held_up_is_not_new_by_either_route(route, told, late, searched) -> None:
    """Q03 A: a COM message is as old as its stamp says, not as new as its arrival."""
    bench = Bench()
    if told:
        bench.receiver.note_clock(search_packet.utc_ticks())
    else:
        assert bench.receiver.submit(encode_request(new_request("1"))) == "accepted"
        bench.work()
    already, request = len(bench.ran), new_request("2")
    text = stamped(request, late)
    if route == "com":
        assert bench.receiver.submit(text) == ("accepted" if searched else "stale")
    else:
        bench.clip.put(text)
        bench.receiver.poll_clipboard()
    bench.work()
    assert len(bench.ran) - already == int(searched)
    assert ["逾時" in e.message for e in bench.events if e.kind == "rejected"] == [True] * (not searched)
    if not searched:
        assert bench.receiver.cancel(request.request_id) == "cancelled"  # certainly never opened
        # Nor does it make the next late one look new
        assert bench.receiver.submit(stamped(new_request("3"), late)) == "stale"
        assert bench.receiver.submit(encode_request(new_request("4"))) == "accepted"


def test_late_message_still_ends_the_search_for_the_order_before_it() -> None:
    bench, seen = Bench(), []
    bench.receiver.note_clock(search_packet.utc_ticks())
    first, second = new_request("1"), new_request("2")

    def during(control) -> None:
        assert bench.receiver.submit(stamped(second, 61.0)) == "stale"
        seen.append((control(), control.begin_opening()))

    bench.during, bench.outcome = during, SearchOutcome("superseded", "x")
    bench.receiver.submit(encode_request(first))
    bench.work()
    assert seen == [(True, False)]


def test_request_that_waited_too_long_for_the_search_before_it_is_not_searched_for() -> None:
    """Q03 B: taken at second 59, its turn comes at second 70."""
    for age, ran in ((40.0, ["1", "2"]), (59.0, ["1"])):
        bench, first, second = Bench(), new_request("1"), new_request("2")
        bench.receiver.note_clock(search_packet.utc_ticks())

        def during(_control) -> None:
            if len(bench.ran) == 1:
                assert bench.receiver.submit(stamped(second, age)) == "accepted"
                bench.now += 11

        bench.during = during
        bench.receiver.submit(encode_request(first))
        bench.work()
        assert [r.accession for r in bench.ran] == ran
        assert not bench.receiver.searching
        if len(ran) == 1:
            assert "逾時" in bench.events[-1].message and bench.receiver.cancel(second.request_id) == "cancelled"
        assert bench.receiver.submit(encode_request(new_request("3"))) == "accepted"


def test_worker_that_starts_late_does_not_search_either() -> None:
    bench, request = Bench(), new_request()
    assert bench.receiver.submit(encode_request(request)) == "accepted"
    bench.now += 61
    bench.work()
    assert bench.ran == [] and [e.kind for e in bench.events] == ["rejected"] and not bench.receiver.searching


@pytest.mark.parametrize("took, clicks", [(89.0, True), (91.0, False)])
def test_search_that_takes_too_long_does_not_click_on_the_patient_any_more(took, clicks) -> None:
    """Q03 C: the right PC stops answering for the request at some time, so opening has to end before."""
    bench, request, seen = Bench(), new_request(), []

    def during(control) -> None:
        bench.now += took
        seen.append((control(), control.begin_opening()))
        bench.now += 60
        seen.append(control())  # after the first click only calling off counts
        bench.outcome = SearchOutcome("opened" if clicks else "superseded", "x")

    bench.during = during
    bench.receiver.submit(encode_request(request))
    bench.work()
    assert seen == ([(False, True), False] if clicks else [(True, False), True])
    outcome = bench.events[-1].outcome
    assert outcome.status == ("opened" if clicks else "failed") and ("逾時" in outcome.summary) == (not clicks)
    assert bench.receiver.cancel(request.request_id) == ("finished" if clicks else "cancelled")


def test_text_put_on_the_clipboard_while_nobody_looked_counts_from_the_last_look() -> None:
    bench = Bench()
    bench.receiver.poll_clipboard()
    bench.clip.put(encode_request(new_request("1")))
    bench.now += 61  # the program was held up; without COM nobody knows how old the text is
    bench.receiver.poll_clipboard()
    assert not bench.jobs and "逾時" in bench.events[-1].message
    bench.clip.put(encode_request(new_request("2")))
    bench.now += 0.1
    bench.receiver.poll_clipboard()
    assert len(bench.jobs) == 1


@pytest.mark.parametrize("change", [-3600, 3600, -300, 300])
def test_right_pc_whose_clock_was_changed_is_understood_after_its_next_pong(monkeypatch, change) -> None:
    clock = [1_797_465_600_000_000_000]
    monkeypatch.setattr(search_packet.time, "time_ns", lambda: clock[0])
    bench = Bench()
    bench.receiver.note_clock(search_packet.utc_ticks())
    assert bench.receiver.submit(encode_request(new_request("1"))) == "accepted"
    bench.work()
    clock[0] += change * 1_000_000_000
    bench.receiver.note_clock(search_packet.utc_ticks())
    assert bench.receiver.submit(encode_request(new_request("2"))) == "accepted"
    bench.work()
    assert bench.receiver.submit(stamped(new_request("3"), 61.0)) == "stale"


def test_message_an_hour_old_is_not_new_because_the_workstation_clock_is_an_hour_behind() -> None:
    """decode_request() alone would take it for a new one."""
    bench, packet = Bench(), encode_request(new_request())
    right_now = search_packet.utc_ticks() + 3600 * 10_000_000
    bench.receiver.note_clock(right_now)
    assert bench.receiver.submit(packet) == "stale"


def test_stamp_is_the_clock_the_pong_tells(monkeypatch) -> None:
    """Also after the clock was set back: stamps ahead of the clock would hide a delay."""
    clock = [1_797_465_600_000_000_000]
    monkeypatch.setattr(search_packet.time, "time_ns", lambda: clock[0])
    for back in (0, 5, 300):
        clock[0] -= back * 1_000_000_000
        assert decode_request(encode_request(new_request())).ticks == search_packet.utc_ticks()


def test_opening_forbidden_during_a_search_is_final_for_that_search_only() -> None:
    bench, may = Bench(), []

    def during(control) -> None:
        if len(bench.ran) == 1:
            bench.receiver.forbid_opening()
        may.append((control(), control.only_find, control.begin_opening()))

    bench.during = during
    for accession in "12":
        bench.receiver.submit(encode_request(new_request(accession)))
        bench.work()
    assert may == [(False, True, False), (False, False, True)]


# ---------------------------------------------------------------- the order of requests


def other_sender(request: SearchRequest, sender: str) -> SearchRequest:
    return SearchRequest(sender + request.request_id[12:], request.patient_id, request.accession, request.study_date)


def test_request_ids_carry_the_sender_and_a_rising_number() -> None:
    first, second = origin_of(new_request().request_id), origin_of(new_request().request_id)
    assert first.sender == second.sender and second.number == first.number + 1
    assert uuid.UUID(new_request().request_id).version == 8
    assert origin_of(uuid.uuid4().hex) is None and origin_of("0" * 32) is None  # tools/RisSearchSender.ps1


@pytest.mark.parametrize("clock", [0, 500, -300])
def test_an_older_order_stamped_again_later_is_still_the_older_one(clock) -> None:
    """W03: the retry renews the time; its place among the orders stays, whatever the clock does."""
    bench = Bench()
    older, newer = new_request("1"), new_request("2")
    now = search_packet.utc_ticks()
    assert bench.receiver.submit(encode_request(newer, now)) == "accepted"
    bench.work()
    late = encode_request(older, now + 1 + clock * 10_000_000)
    assert bench.receiver.submit(late) == "stale"
    bench.clip.put(late)
    bench.receiver.poll_clipboard()
    assert not bench.jobs
    # And a newer one is taken although its clock is behind
    assert bench.receiver.submit(encode_request(new_request("3"), now - 60 * 10_000_000)) == "accepted"


def test_orders_of_a_right_pc_that_was_restarted_are_over() -> None:
    bench = Bench()
    before = [other_sender(new_request(a), "a" * 12) for a in "12"]
    after = other_sender(new_request("3"), "b" * 12)
    assert bench.receiver.submit(encode_request(before[0])) == "accepted"
    bench.work()
    assert bench.receiver.submit(encode_request(after)) == "accepted"
    bench.work()
    assert bench.receiver.submit(encode_request(before[1])) == "stale"  # stamped later than `after`
    # One that was never heard of before is told by its time
    unheard = encode_request(other_sender(new_request("4"), "c" * 12), search_packet.utc_ticks() - 600_000_000)
    assert bench.receiver.submit(unheard) == "stale"


def test_cancel_also_outdates_what_was_sent_before_the_cancelled_request() -> None:
    bench = Bench()
    first, second = new_request("1"), new_request("2")
    assert bench.receiver.cancel(second.request_id) == "not_received"
    bench.clip.put(encode_request(first))
    bench.receiver.poll_clipboard()
    assert not bench.jobs and bench.receiver.submit(encode_request(first)) == "stale"


def test_unsafe_outcome_stops_receiving() -> None:
    bench = Bench()
    bench.outcome = SearchOutcome("failed", "wrong images", double_clicked=True, safe_to_continue=False)
    bench.during = lambda _s: bench.receiver.submit(encode_request(new_request("2")))
    bench.receiver.submit(encode_request(new_request("1")))
    bench.work()
    assert len(bench.ran) == 1 and not bench.receiver.enabled
    assert bench.receiver.submit(encode_request(new_request())) == "disabled"


def test_crashing_search_stops_receiving() -> None:
    bench = Bench()

    def crash(_superseded) -> None:
        raise RuntimeError("0012345")

    bench.during = crash
    bench.receiver.submit(encode_request(new_request()))
    bench.work()
    assert not bench.receiver.enabled and "0012345" not in bench.events[-1].outcome.summary


def test_bad_message_is_reported_once_and_a_corrected_retry_is_taken() -> None:
    bench, request = Bench(), new_request()
    stale = encode_request(request, 5)
    assert bench.receiver.submit(stale) == "invalid"
    bench.clip.put(stale)
    bench.receiver.poll_clipboard()
    assert [e.kind for e in bench.events] == ["rejected"]
    assert bench.receiver.submit(encode_request(request)) == "accepted"


# ---------------------------------------------------------------- one COM link, both directions


class Cable:
    def __init__(self, **link_options) -> None:
        self.bus = MockSerialBus()
        self.bus.connect("COM5", "COM6")
        self.reports: list[str] = []
        self.report_delay = 0.0
        self.right = SerialReceiverManager(
            self._on_report,
            port_factory=self.bus.make_factory("right"),
            port_lister=lambda: self.bus.listed_ports("right"),
            scan_interval_s=0.05,
            search_ack_timeout_s=0.3,
        )
        self.left = WorkstationComLink(
            port_factory=self.bus.make_factory("left"),
            port_lister=lambda: self.bus.listed_ports("left"),
            heartbeat_s=0.05,
            rescan_s=0.05,
            ping_timeout_s=0.1,
            **link_options,
        )
        self.right.start()

    def _on_report(self, _port: str, raw: str) -> dict:
        time.sleep(self.report_delay)
        self.reports.append(raw)
        return {"status": "applied"}

    def listen(self, handle) -> None:
        self.left.start_listening(handle)
        assert wait_for(self.right.listening_ports)

    def close(self) -> None:
        self.left.close()
        self.right.stop()


@pytest.fixture
def cable():
    c = Cable()
    yield c
    c.close()


def test_search_is_accepted_over_com_and_the_ack_is_the_receivers_answer(cable) -> None:
    got = []
    answers = iter(["accepted", "duplicate", "paused", "busy", "disabled", "invalid"])
    cable.listen(lambda packet: got.append(packet) or next(answers))
    packet = encode_request(new_request())
    results = [cable.right.send_search(packet) for _ in range(6)]
    assert [r.status for r in results] == ["accepted", "duplicate", "paused", "busy", "disabled", "invalid"]
    assert [r.ok for r in results] == [True, True, False, False, False, False]
    assert got == [packet] * 6


def test_cancel_over_com_and_to_a_workstation_that_does_not_know_it(cable) -> None:
    asked = []
    cable.left.start_listening(lambda _packet: "accepted", "auto", lambda rid: asked.append(rid) or "cancelled")
    assert wait_for(cable.right.listening_ports)
    request = new_request()
    assert cable.right.send_search(encode_request(request)).ok
    assert cable.right.cancel_search(request.request_id) == "cancelled" and asked == [request.request_id]
    cable.left._answer_cancel = lambda *_a: None  # an older version ignores the message
    assert cable.right.cancel_search("b" * 32) == "no_listener"
    assert cable.right.send_search(encode_request(new_request())).ok  # and still counts as listening
    cable.left.stop_listening()
    assert wait_for(lambda: not cable.right.listening_ports())
    assert cable.right.cancel_search("c" * 32) == "no_listener"


def test_search_whose_reply_was_lost_is_called_off_on_the_same_port(cable) -> None:
    bench, request = Bench(), new_request()

    def handle(packet: str) -> str:
        status = bench.receiver.submit(packet)
        time.sleep(0.4)  # the right PC gives up waiting
        return status

    cable.left._heartbeat_s = 30.0  # no heartbeat in between makes the port count as listening again
    cable.left.start_listening(handle, "auto", bench.receiver.cancel)
    assert wait_for(cable.right.listening_ports)
    assert cable.right.send_search(encode_request(request)).status == "ack_timeout"
    assert not cable.right.listening_ports()
    assert wait_for(lambda: cable.right.cancel_search(request.request_id) == "cancelled", 2.0)
    seen = []
    bench.during = lambda control: seen.append((control(), control.begin_opening()))
    bench.work()
    assert seen == [(True, False)]


def test_workstation_that_cannot_tell_never_says_that_nothing_was_opened(cable) -> None:
    def broken(_rid: str) -> str:
        raise RuntimeError

    cable.left.start_listening(lambda _packet: "accepted", "auto", broken)
    assert wait_for(cable.right.listening_ports)
    request = new_request()
    assert cable.right.send_search(encode_request(request)).ok
    assert cable.right.cancel_search(request.request_id) == "error"
    cable.left._listener = None
    assert cable.right.cancel_search(request.request_id) == "disabled"


@pytest.mark.parametrize("answer", ["cancelled", "not_received", "unknown"])
def test_a_restarted_or_older_workstation_does_not_know_what_was_opened(cable, answer) -> None:
    """M06: only the program that got the search can say that nothing was opened."""
    cable.left.start_listening(lambda _packet: "accepted", "auto", lambda _rid: answer)
    assert wait_for(cable.right.listening_ports)
    first, second = new_request("1"), new_request("2")
    assert cable.right.send_search(encode_request(first)).ok
    assert cable.right.cancel_search(first.request_id) == answer
    assert cable.right.send_search(encode_request(second)).ok
    for session in ("f" * 32, ""):  # started again; a version that does not tell
        cable.left.session = session
        assert cable.right.cancel_search(second.request_id) == "unknown"
    # Sent by clipboard only, so nobody knows to which program
    assert cable.right.cancel_search(new_request("3").request_id, by_clipboard=True) == "unknown"


class FakePort:
    """One listening COM port of the right PC whose workstation answers as told; None: not at all."""

    def __init__(self, manager, name: str, session: str, *answers) -> None:
        self.port, self.session, self.is_open = name, session, True
        self.answers, self.cancel_answer, self.asked = list(answers), "cancelled", []
        right = serial_link._RightPort(self)
        right.session, right.listening_until = session, float("inf")
        self.right = right
        manager._open_ports[name] = right

    def request(self, frame, _matches, _timeout):
        if frame["type"] == "search_cancel":
            self.asked.append(frame["id"])
            status = self.cancel_answer
        else:
            status = self.answers.pop(0)
            if isinstance(status, Exception):
                raise status
        return None if status is None else {"status": status, "session": self.session, "id": frame["id"]}


@pytest.mark.parametrize("silence", [None, OSError("unplugged")])
@pytest.mark.parametrize("second_answer", ["busy", "accepted", "disabled", "paused"])
def test_answer_of_a_second_port_does_not_hide_the_silent_first_one(silence, second_answer) -> None:
    """M02: port 1 took the search and its answer was lost."""
    manager = SerialReceiverManager(lambda *_a: {})
    first = FakePort(manager, "COM1", "1" * 32, silence)
    second = FakePort(manager, "COM2", "2" * 32, second_answer)
    request = new_request()
    sent = manager.send_search(encode_request(request))
    assert (sent.status, sent.port, sent.uncertain) == (second_answer, "COM2", True)
    second.cancel_answer = "not_received"
    for answer, expected in (
        (None, "no_listener"), ("unknown", "unknown"), ("opening", "opening"), ("cancelled", "cancelled"),
        ("finished", "finished"),
    ):
        first.cancel_answer = answer
        assert manager.cancel_search(request.request_id) == expected
    assert len(first.asked) == len(second.asked) == 5
    second.cancel_answer = "opening"  # what any of them has opened counts
    assert manager.cancel_search(request.request_id) == "opening"


def test_cancel_of_a_search_that_was_on_the_clipboard_needs_everybody_and_proves_nothing() -> None:
    """P01: COM1 was busy; COM2 was listening too and may have taken the text from the clipboard. Q01: so
    may a third one that is not on COM at all, whatever the other two say about themselves."""
    for first_answer, second_answer, expected in (
        ("not_received", None, "no_listener"), ("not_received", "unknown", "unknown"),
        ("not_received", "disabled", "disabled"), ("not_received", "opening", "opening"),
        ("not_received", "finished", "unknown"), ("finished", None, "no_listener"), ("finished", "finished", "unknown"),
        ("not_received", "not_received", "unknown"), ("cancelled", "cancelled", "unknown"),
    ):
        manager, request = SerialReceiverManager(lambda *_a: {}), new_request()
        first = FakePort(manager, "COM1", "1" * 32, "busy")
        second = FakePort(manager, "COM2", "2" * 32)
        first.cancel_answer, second.cancel_answer = first_answer, second_answer
        assert manager.send_search(encode_request(request)).status == "busy"
        assert manager.cancel_search(request.request_id, by_clipboard=True) == expected
        assert len(first.asked) == len(second.asked) == 1
        # Never on the clipboard: only the port it went out on can have it
        assert manager.cancel_search(request.request_id) == first_answer
        assert len(second.asked) == 1


def test_workstation_that_is_gone_since_the_clipboard_was_used_still_counts() -> None:
    manager, request = SerialReceiverManager(lambda *_a: {}), new_request()
    first, second = FakePort(manager, "COM1", "1" * 32, "busy"), FakePort(manager, "COM2", "2" * 32)
    manager.send_search(encode_request(request))
    first.cancel_answer = "finished"
    second.right.listening_until = 0.0  # its heartbeat is late: asked all the same
    second.cancel_answer = "opening"
    assert manager.cancel_search(request.request_id, by_clipboard=True) == "opening"
    second.is_open = False
    assert manager.cancel_search(request.request_id, by_clipboard=True) == "no_listener"
    late = FakePort(manager, "COM3", "3" * 32)  # started since: does not know what it did before
    late.cancel_answer = "not_received"
    second.is_open, second.cancel_answer = True, "finished"
    assert manager.cancel_search(request.request_id, by_clipboard=True) == "unknown"


def test_uncertain_port_is_settled_only_by_its_own_program() -> None:
    manager, request = SerialReceiverManager(lambda *_a: {}), new_request()
    port = FakePort(manager, "COM1", "1" * 32, None, "disabled", "busy", None, "busy")
    packet = encode_request(request)

    def send() -> tuple[str, bool]:
        port.right.listening_until = float("inf")
        result = manager.send_search(packet)
        return result.status, result.uncertain

    assert send() == ("ack_timeout", True)
    assert send() == ("disabled", True)  # nobody looked whether it is known
    assert send() == ("busy", False)     # it would have said that it has it
    assert send() == ("ack_timeout", True)
    port.session = port.right.session = "2" * 32  # started again: does not know what it did before
    assert send() == ("busy", True)


def test_replugged_workstation_is_asked_at_its_new_port() -> None:
    manager, request = SerialReceiverManager(lambda *_a: {}), new_request()
    old = FakePort(manager, "COM1", "1" * 32, None)
    assert manager.send_search(encode_request(request)).uncertain
    old.is_open = False
    assert manager.cancel_search(request.request_id) == "no_listener"
    other = FakePort(manager, "COM3", "3" * 32)
    other.cancel_answer = "not_received"
    assert manager.cancel_search(request.request_id) == "no_listener"  # another workstation cannot tell
    FakePort(manager, "COM2", "1" * 32)
    assert manager.cancel_search(request.request_id) == "cancelled"


def test_clipboard_only_workstation_is_not_covered_by_the_two_on_com() -> None:
    """Q01: COM1 has finished, COM2 never got it; a third workstation without COM still searches."""
    manager, request = SerialReceiverManager(lambda *_a: {}), new_request()
    first = FakePort(manager, "COM1", "1" * 32, "busy")
    second = FakePort(manager, "COM2", "2" * 32)
    packet = encode_request(request)
    manager.send_search(packet)
    com1, third = Bench(), Bench()
    for bench in (com1, third):
        bench.clip.put(packet)
        bench.receiver.poll_clipboard()
    com1.work()
    first.cancel_answer, second.cancel_answer = com1.receiver.cancel(request.request_id), "not_received"
    assert first.cancel_answer == "finished"
    assert manager.cancel_search(request.request_id, by_clipboard=True) == "unknown"
    opened = []
    third.during = lambda control: opened.append(control.begin_opening())
    third.work()
    assert opened == [True]


def test_late_answer_to_an_earlier_attempt_is_not_the_answer_to_this_one(cable) -> None:
    """The first "busy" arrives when the same search has been sent again and is accepted."""
    answers, sent_twice = iter(["busy", "accepted"]), threading.Event()
    real = cable.left._answer
    held = []

    def answer(channel, kind, rid, status, number=None) -> None:
        if status == "busy":
            held.append((channel, kind, rid, status, number))
            return
        for late in held:
            real(*late)
        time.sleep(0.05)
        real(channel, kind, rid, status, number)
        sent_twice.set()

    cable.left._answer = answer
    cable.listen(lambda _packet: next(answers))
    packet = encode_request(new_request())
    assert cable.right.send_search(packet).status == "ack_timeout"
    assert wait_for(cable.right.listening_ports)
    result = cable.right.send_search(packet)
    assert result.status == "accepted" and sent_twice.is_set()


def test_pong_tells_the_clock_and_only_the_answer_to_this_ping_counts(cable) -> None:
    told = []
    cable.left.on_right_clock = lambda ticks, delay: told.append((ticks, delay))
    cable.listen(lambda _packet: "accepted")
    assert wait_for(lambda: len(told) > 1)
    ticks, delay = told[-1]
    assert abs(search_packet.utc_ticks() - ticks) < 5 * 10_000_000 and 0 <= delay < 0.2

    class Channel:
        stream = "a"

        def __init__(self, change) -> None:
            self.change, self.peers = change, []

        def note_peer(self, peer) -> None:
            self.peers.append(peer)

        def request(self, frame, matches, _timeout):
            pong = {"type": "pong", "app": serial_link.APP_RIGHT_ID, "n": frame["n"], "clock": 5, **self.change}
            pong = {name: value for name, value in pong.items() if value is not None}
            return pong if matches(pong) else None

    told.clear()
    cable.left.stop_listening()
    time.sleep(0.1)
    told.clear()
    for change in ({"n": None, "clock": None}, {"n": None}, {"clock": "5"}, {"clock": True}):  # older version first
        channel = Channel(change)
        assert cable.left._ping(channel) and len(channel.peers) == 1 and told == []
    late = Channel({"n": -1, "stream": "old", "features": ["crc"]})  # the answer to another ping
    assert not cable.left._ping(late) and late.peers == [] and told == []
    assert cable.left._ping(Channel({})) and told[0][0] == 5


def test_no_listener_is_known_without_waiting(cable) -> None:
    assert wait_for(cable.right.active_ports)
    started = time.monotonic()
    assert cable.right.send_search(encode_request(new_request())).status == "no_listener"
    assert time.monotonic() - started < 0.1


def test_reports_and_searches_share_one_open_port(cable) -> None:
    """Both directions at once, while applying a report on the right PC is slow."""
    cable.report_delay = 0.15
    cable.listen(lambda _packet: "accepted")
    opened = cable.bus.open_counts["left:COM5"]
    results = []
    sender = threading.Thread(target=lambda: results.extend(cable.left.send_payload(REPORT) for _ in range(3)))
    sender.start()
    searches = []
    while sender.is_alive():
        searches.append(cable.right.send_search(encode_request(new_request())).status)
    sender.join()
    assert [r.status for r in results] == ["applied"] * 3 and len(cable.reports) == 3
    assert len(searches) >= 3 and set(searches) == {"accepted"}
    assert cable.bus.open_counts["left:COM5"] == opened


def test_lost_reply_then_clipboard_searches_once(cable) -> None:
    bench = Bench()

    def handle(packet: str) -> str:
        status = bench.receiver.submit(packet)
        time.sleep(0.4)  # the right PC gives up waiting
        return status

    cable.listen(handle)
    packet = encode_request(new_request())
    assert cable.right.send_search(packet).status == "ack_timeout"
    bench.clip.put(packet)
    bench.receiver.poll_clipboard()
    bench.work()
    assert len(bench.ran) == 1


def test_stop_listening_is_told_to_the_right_pc_and_frees_the_port(cable) -> None:
    cable.listen(lambda _packet: "accepted")
    started = time.monotonic()
    cable.left.stop_listening()
    assert time.monotonic() - started < 0.05
    assert wait_for(lambda: not cable.right.listening_ports(), 0.6)
    assert cable.left.send_payload(REPORT).ok  # reports go on without listening


def test_replugged_cable_is_found_again(cable) -> None:
    cable.listen(lambda _packet: "accepted")
    cable.bus.unplug("COM5", "COM6")
    assert wait_for(lambda: not cable.right.listening_ports())
    assert not cable.right.send_search(encode_request(new_request())).ok
    cable.bus.connect("COM7", "COM8")
    assert wait_for(cable.right.listening_ports, 5.0)
    assert cable.right.send_search(encode_request(new_request())).port == "COM8"


def test_close_does_not_wait_for_a_stuck_port() -> None:
    release = threading.Event()

    class Stuck:
        def __init__(self, port: str, baudrate: int = 0) -> None:
            pass

        def write_line(self, _text: str) -> None:
            release.wait(5)

        def read_line(self, _timeout: float = 0.25) -> None:
            release.wait(5)

        def close(self) -> None:
            pass

    link = WorkstationComLink(port_factory=Stuck, port_lister=lambda: ["COM1"])
    link.start_listening(lambda _p: "accepted")
    time.sleep(0.1)
    started = time.monotonic()
    link.close()
    assert time.monotonic() - started < 0.1
    link.start_listening(lambda _p: "accepted")  # after close: stays closed
    assert link.listening_port == ""
    release.set()
