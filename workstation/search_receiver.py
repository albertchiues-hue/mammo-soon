"""Takes search requests from COM and the clipboard and runs them one at a time.

Both routes share one lock and one memory of request ids, so a request that arrives twice
(a lost COM reply followed by the clipboard fallback) is searched once. They also share the place of
the newest message, so an older order still on the clipboard cannot replace a newer one.

A message may be old when it is looked at: text waits on the clipboard while findings are entered, a
shared clipboard may deliver it late or again, and a COM message may be held up as well. A request may
also wait here for the search before it. How old it is is therefore worked out once, for both routes, when
it is taken: since it can have been on the clipboard here and, as soon as the clock of the right PC is
known, since it was stamped. That age goes on counting with the request. It is not searched for once it is
older than REQUEST_TTL_S, asked again when the search really starts, and the patient is not clicked on once
it is older than OPEN_TTL_S.

The clocks of the two computers may differ by many minutes, so a stamp alone does not tell an old message
from a clock that is slow. The difference is constant, a delay is not:

* The right PC tells its clock with every pong. The stamp is then compared with that clock, whatever ours
  says, and there is no limit to the difference.
* Without COM, no message can arrive before it was sent. Every message therefore shows the largest value the
  difference can have, and the smallest of these is kept. A later message that seems older than that was
  held up; one that seems newer corrects the value.
* The first message without COM has nothing to be compared with. It is refused only when even clocks that
  differ by MAX_CLOCK_SKEW_S could not make it new. Its age then counts from when the clipboard changed.

The place of the newest search survives a restart of this program, see SearchOrderStore, so an older order that
is still on the clipboard is refused then too, and so do the ids that were taken or given up, so that the newest one
is not searched for twice. Which right-PC app is running, the last search it has made and the ones it still wants
come with every pong, see SearchReceiver.note_order(), and are kept in the same way. That lets the searches of a
restarted right PC in, whatever its clock says now, calls off those of the run before, and makes up for a cancel that
was lost, also when the search itself arrives only afterwards.

Nobody but the right PC itself can tell a clock that was set back from a delay. Such messages are refused,
until its next pong or until receiving is switched on again.
"""

from __future__ import annotations

import enum
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from itertools import islice
from typing import Callable, NamedTuple

from workstation.clipboard_win import clipboard_sequence, get_clipboard_text
from workstation.local_search import SearchOutcome
from workstation.search_order_store import KEPT_IDS, NewestSearch, SearchOrderStore
from workstation.search_packet import (
    LONGEST_HIDDEN_DELAY_S,
    MAX_CLOCK_SKEW_S,
    OPEN_TTL_S,
    REQUEST_TTL_S,
    SEARCH_PREFIX,
    PacketError,
    SearchRequest,
    could_be_new,
    decode_request,
    origin_of,
    request_id_of,
    seconds,
    to_ticks,
    utc_ticks,
    valid_sender,
)

# Far more than one run of the program sees; after that nobody can say any more what never arrived
_REMEMBERED_IDS = 20_000
_REMEMBERED_SENDERS = 64
_EXPIRED = "叫片已逾時，未搜尋。若 RIS 仍停在該檢單，請在右機按「重送目前檢單」。"
_EXPIRED_BY_STAMP = _EXPIRED + "若重送後仍顯示逾時，請取消再重新勾選「接收右機 RIS 換片」。"
_UNKNOWN_AGE = (
    f"無法判斷叫片是否過期（與左機時間相差超過 {MAX_CLOCK_SKEW_S // 60} 分鐘），未搜尋。"
    "若 RIS 仍停在該檢單，請在右機按「重送目前檢單」。"
)
_EXPIRED_UNOPENED = "叫片已逾時，未開片。若 RIS 仍停在該檢單，請在右機按「重送目前檢單」。"
_ROUNDING_S = 0.001  # stamps are large numbers
# Two PC clocks move apart by less than this per second. Without a pong for weeks that adds up
_CLOCK_DRIFT = 1e-4


class _Past(enum.Enum):
    """What is known about a request that was here before. The values are the answers to a cancel."""

    MAY_HAVE_OPENED = "finished"
    NOT_OPENED = "cancelled"  # certainly not, and it will not
    UNKNOWN = "unknown"  # refused from now on, but what became of it earlier is forgotten


_ACKS = {_Past.MAY_HAVE_OPENED: "duplicate", _Past.NOT_OPENED: "cancelled", _Past.UNKNOWN: "unknown"}


class ReceiverEvent(NamedTuple):
    kind: str  # "started" | "finished" | "rejected" | "dropped": accepted, but given up before it was started
    request: SearchRequest | None = None
    outcome: SearchOutcome | None = None
    message: str = ""


class _Arrival(NamedTuple):
    """When a message arrived, by our clock. The same moment twice for a message that came by COM."""

    since: float  # the earliest time it can have been here
    seen: float  # when it was first noticed


class _Told(NamedTuple):
    """What the right PC has said about its searches, see SearchReceiver.note_order()."""

    sender: str = ""
    upto: int = 0
    wanted: frozenset[str] = frozenset()

    def called_off(self, request_id: str) -> bool:
        """Has it said that it does not want this one any more? That is final."""
        origin = origin_of(request_id)
        return (
            origin is not None and origin.sender == self.sender and origin.number <= self.upto
            and request_id not in self.wanted
        )

    def and_then(self, said: _Told) -> _Told:
        """With one more message. The right PC never wants a search again that it has called off, so it does
        not matter in which order two messages of the same run are looked at."""
        if said.sender != self.sender:
            return said
        wanted = (rid for rid in self.wanted | said.wanted if not self.called_off(rid) and not said.called_off(rid))
        return _Told(said.sender, max(self.upto, said.upto), frozenset(wanted))


class _Taken(NamedTuple):
    request: SearchRequest
    since: float  # when it was sent at the latest, by our clock


class SearchControl:
    """What a running search has to ask. Calling it tells whether the search was called off or takes
    too long to open anything.

    The search calls begin_opening() right before its first click on the patient row. That and
    calling off exclude each other, so a search reported as cancelled has not clicked and will not.
    """

    def __init__(self, lock: threading.Lock, too_late: Callable[[], bool] = lambda: False) -> None:
        self._lock = lock
        self._too_late = too_late
        self.cancelled = False  # both are written with the lock held
        self.opening = False
        self.only_find = False  # the user changed "open the images" during this search; final too

    def __call__(self) -> bool:
        return self.cancelled or self.late

    @property
    def late(self) -> bool:
        """RIS may have moved on by now. No longer asked once the first click was made in time."""
        return not self.opening and self._too_late()

    def begin_opening(self) -> bool:
        with self._lock:
            if self.cancelled or self.only_find or self.late:
                return False
            self.opening = True
            return True


RunSearch = Callable[[SearchRequest, SearchControl], SearchOutcome]


def _spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="MammoLocalSearch").start()


class SearchReceiver:
    """`run(request, control)` does the search on a worker thread; `notify` is called there too
    (or on the thread that delivered a bad message), so a GUI has to forward it to its own thread.

    A request that arrives during a search replaces any other waiting one, and the running search
    then stops before opening images: RIS has already moved on. So it does when receiving is
    switched off, paused or blocked. That is final for this search, also if receiving is on again
    a moment later. There is never more than one worker.
    """

    def __init__(
        self,
        run: RunSearch,
        notify: Callable[[ReceiverEvent], None],
        *,
        read_clipboard: Callable[[], str] = get_clipboard_text,
        read_sequence: Callable[[], int] = clipboard_sequence,
        spawn: Callable[[Callable[[], None]], None] = _spawn,
        clock: Callable[[], float] = time.monotonic,
        order: SearchOrderStore | None = None,
    ) -> None:
        """`order` keeps the place of the newest search and what became of it for the next run of the program."""
        self._run = run
        self._notify = notify
        self._read_clipboard = read_clipboard
        self._read_sequence = read_sequence
        self._spawn = spawn
        self._clock = clock
        self._lock = threading.Lock()
        self._enabled = False
        self._paused = False
        self._blocked = False
        self._running: SearchRequest | None = None
        self._waiting: _Taken | None = None
        self._control = SearchControl(self._lock)  # of the running search; every search has its own
        # Kept while receiving is off: an older order may still arrive after it is on again
        self._order = order
        known = order.load() if order is not None else NewestSearch()
        self._newest_ticks = known.ticks
        # The newest request number of every sender; the last one is the right PC that is running now
        self._newest_numbers: OrderedDict[str, int] = OrderedDict(known.numbers)
        # Those of the last run may have opened something or not, but are not searched for again
        self._seen: OrderedDict[str, _Past] = OrderedDict((rid, _Past.UNKNOWN) for rid in known.done)
        # What was called off stays so: it may still be on its way from the clipboard of the other computer
        self._told = _Told(known.told_by, known.told_upto, frozenset(known.wanted))
        self._dropped: list[tuple[SearchRequest, str]] = []  # still to be told, see _tell_dropped()
        self._forgot = False  # an id had to be dropped from _seen
        self._last_bad = ""
        self._clip_seq = 0
        self._looked = clock()  # the last time the clipboard was found unchanged
        self._noticed = (0, _Arrival(0.0, 0.0))  # the latest clipboard change
        # Our clock minus the right PC's and when that was learned; None while not known
        self._clock_offset: tuple[float, float] | None = None
        self._clock_told = False  # it told us itself; otherwise only the largest value it can have

    # --- state ---
    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def searching(self) -> bool:
        return self._running is not None

    @property
    def state(self) -> str:
        """For the right PC: "off", "paused", "busy" or "ready"."""
        if not self._enabled:
            return "off"
        return "paused" if self._paused else "busy" if self._blocked else "ready"

    def start(self) -> None:
        self._skip_clipboard()
        with self._lock:
            self._enabled = True
            self._clock_offset, self._clock_told = None, False  # the way out when a clock was changed

    def stop(self) -> None:
        """Take nothing more. A running search ends before opening images; nobody waits for it."""
        with self._lock:
            self._enabled = False
            self._call_off()
        self._tell_dropped()

    def flush(self, timeout_s: float) -> bool:
        """At the end of the program: wait until the order is on the disk, but no longer than this. False: it
        is not, so the next run may take a search again that has had its turn."""
        return self._order is None or self._order.flush(timeout_s)

    def log_unsaved(self) -> None:
        """After flush() was False. This is one more thing for the disk to do."""
        if self._order is not None:
            self._order.log_unsaved()

    def halt(self) -> str:
        """stop() for the right PC. Never blocks; what it can be told: "off" when nothing was taken anyway,
        "opening" when a search is clicking or has just opened images, "stopped" otherwise."""
        with self._lock:
            opening = self._running is not None and self._control.opening
            was_on = self._enabled or self._running is not None
            self._enabled = False
            self._call_off()
        self._tell_dropped()
        return "opening" if opening else "stopped" if was_on else "off"

    def set_paused(self, paused: bool) -> None:
        """Paused while the user calibrates. Requests of that time are not made up for later."""
        if paused == self._paused:
            return
        if not paused:
            self._skip_clipboard()
        with self._lock:
            self._paused = paused
            if paused:
                self._call_off()
        self._tell_dropped()

    def set_blocked(self, blocked: bool) -> None:
        """Blocked while findings are being entered or not sent yet: COM gets "busy", a clipboard
        request waits on the clipboard until that is over or the right PC takes it back."""
        with self._lock:
            self._blocked = blocked
            if blocked:
                self._call_off()
        self._tell_dropped()

    def forbid_opening(self) -> None:
        """The search running now may only find the patient, whatever is allowed again later."""
        with self._lock:
            self._control.only_find = True

    def _call_off(self, why: str = "cancelled") -> None:
        """Under the lock: the waiting request is dropped and the running search ends early."""
        self._drop_waiting(why)
        self._control.cancelled = True
        if self._running is not None and not self._control.opening:
            self._remember(self._running.request_id, _Past.NOT_OPENED)

    def _drop_waiting(self, why: str = "cancelled") -> None:
        """Under the lock. The right PC has been told that it was accepted, so it hears of the end as well:
        `why` is "cancelled", or "superseded" by a newer order. Followed by _tell_dropped()."""
        dropped, self._waiting = self._waiting, None
        if dropped is not None:
            self._remember(dropped.request.request_id, _Past.NOT_OPENED)
            self._dropped.append((dropped.request, why))

    def _tell_dropped(self) -> None:
        """Without the lock, because whoever is told may ask something here."""
        with self._lock:
            dropped, self._dropped = self._dropped, []
        for request, why in dropped:
            self._notify(ReceiverEvent("dropped", request, SearchOutcome(why, "")))

    # --- time ---
    def note_clock(self, ticks: int, delay_s: float = 0.0) -> None:
        """The clock of the right PC, just asked over COM; the answer took `delay_s` at most."""
        with self._lock:
            now = self._clock()
            self._clock_offset, self._clock_told = (now - delay_s - seconds(ticks), now), True

    def _offset(self) -> float | None:
        """Under the lock: our clock minus the right PC's, as far as known."""
        if self._clock_offset is None:
            return None
        offset, learned = self._clock_offset
        return offset + _CLOCK_DRIFT * (self._clock() - learned)

    def _sent_since(self, request: SearchRequest, arrival: _Arrival) -> float | None:
        """Under the lock: when this message was sent at the latest, by our clock. None: nobody can tell,
        because the clocks differ too much or one was changed."""
        now = self._clock()
        if now - arrival.since > REQUEST_TTL_S:
            return arrival.since  # too old whatever the stamp says
        if not self._clock_told:
            behind = seconds(utc_ticks() - request.ticks) - (now - arrival.seen)
            if not could_be_new(behind):
                return None
            self._learn_clock(arrival.seen - seconds(request.ticks))
        offset = self._offset()
        assert offset is not None
        by_stamp = seconds(request.ticks) + offset
        if by_stamp - now > MAX_CLOCK_SKEW_S:
            return None
        return min(arrival.since, by_stamp)

    def _too_old(self, taken: _Taken, limit_s: float) -> bool:
        return self._clock() - taken.since > limit_s + _ROUNDING_S

    def _learn_clock(self, offset: float) -> None:
        """Under the lock: a message shows that the clocks differ by `offset` at most; it may have been held
        up. A larger one than known is only believed when no delay can explain it, so that a message that
        was held up does not make the ones after it look new."""
        known = self._offset()
        if known is None or offset < known or offset - known > LONGEST_HIDDEN_DELAY_S:
            self._clock_offset = (offset, self._clock())

    def _latest_stamp(self) -> int:
        """Under the lock: no message of the right PC can have a later stamp than this by now."""
        offset = self._offset()
        if offset is None:
            return utc_ticks() + to_ticks(MAX_CLOCK_SKEW_S)
        return to_ticks(self._clock() - offset + REQUEST_TTL_S)

    # --- requests ---
    def submit(self, packet: str) -> str:
        """A request from COM. Never blocks; returns the search_ack status. For an id that was here
        before: "duplicate" when it is being searched for or was, "cancelled" when it was given up
        without opening anything and "unknown" when that is forgotten. It is not searched for again
        under this id."""
        return self._take(packet)

    def cancel(self, request_id: str) -> str:
        """RIS left this order without a new one to open. Never blocks; returns the cancel_ack status:

        "cancelled"     it had not clicked on the patient and will not
        "not_received"  it never arrived since this program was started, and is refused from now on
        "unknown"       not remembered, which proves nothing, also when asked again
        "opening"       too late: it is clicking, or checking the images it just opened
        "finished"      too late: the search is over

        Only after the first two may the right PC send the same order again by itself. It has to
        check itself that this is still the program it sent the request to.
        """
        try:
            with self._lock:
                if given_up := self._give_up(request_id):
                    return given_up
                if request_id in self._seen:
                    return self._seen[request_id].value
                self._refuse_unseen(request_id)  # a late copy from the clipboard is not wanted
                self._note_number(request_id)
                return "unknown" if self._forgot else "not_received"
        finally:
            self._tell_dropped()

    def _give_up(self, request_id: str) -> str:
        """Under the lock: "cancelled" or "opening" for the waiting or running request, "" for any other."""
        if self._waiting is not None and self._waiting.request.request_id == request_id:
            self._drop_waiting()
            return "cancelled"
        if self._running is not None and self._running.request_id == request_id:
            self._control.cancelled = True  # between the two clicks this still stops the second
            if self._control.opening:
                return "opening"
            self._remember(request_id, _Past.NOT_OPENED)
            return "cancelled"
        return ""

    def note_order(self, sender: str, upto: int, wanted: list[str]) -> None:
        """What the right PC says with a pong: it is `sender`, `upto` is the number of the last search it
        has made, and only those with the ids `wanted` are for the order RIS shows now.

        That calls off its other searches, unless they are later than `upto`: such a one was made after this
        message. It is remembered, because one of them may still be on the clipboard or on its way.

        Searches of another sender are called off too: the right PC has been started again since and does not
        want them. One without a sender is another program's, which the right PC knows nothing about."""
        if not valid_sender(sender):
            return
        said = _Told(sender, upto, frozenset(
            rid for rid in wanted if (origin := origin_of(rid)) is not None and origin.sender == sender))
        with self._lock:
            before, self._told = self._told, self._told.and_then(said)
            newest = self._newest_numbers
            another = not newest or next(reversed(newest)) != sender
            if another:
                newest[sender] = newest.pop(sender, 0)
            if another or self._told != before:  # not with every heartbeat
                self._keep_order()
            for request in (self._waiting and self._waiting.request, self._running):
                origin = origin_of(request.request_id) if request is not None else None
                if origin is not None and (origin.sender != sender or self._told.called_off(request.request_id)):
                    self._give_up(request.request_id)
        self._tell_dropped()

    def poll_clipboard(self) -> None:
        """Call regularly from one thread while enabled."""
        if not self._enabled or self._paused:
            return
        looked, sequence = self._clock(), self._read_sequence()
        if sequence == self._clip_seq:
            self._looked = looked
        if not sequence or sequence == self._clip_seq:
            return
        if sequence != self._noticed[0]:
            # Changed some time since the last look, which is long ago when this thread was held up
            self._noticed = (sequence, _Arrival(self._looked, looked))
            self._looked = looked
        if self._blocked:
            return  # it waits, and grows older
        try:
            text = self._read_clipboard()
        except OSError:
            return  # in use by another program; looked at again next time
        self._clip_seq = sequence
        if text.startswith(SEARCH_PREFIX):
            self._take(text, self._noticed[1])

    def _refuse_bad(self, packet: str, message: str) -> str:
        if not self._enabled:
            return "disabled"
        # Reported once, not once per route. Its id is not marked as seen: a retry may be valid
        rid = request_id_of(packet)
        with self._lock:
            known = bool(rid) and rid == self._last_bad
            self._last_bad = rid
        if not known:
            self._notify(ReceiverEvent("rejected", message=message))
        return "invalid"

    def _take(self, packet: str, arrival: _Arrival | None = None) -> str:
        """`arrival`: when it was put on the clipboard; None for a message that came by COM just now."""
        try:
            return self._decide(packet, arrival)
        finally:
            self._tell_dropped()

    def _decide(self, packet: str, arrival: _Arrival | None) -> str:
        try:
            request = decode_request(packet)
        except PacketError as exc:
            return self._refuse_bad(packet, str(exc))

        control, expired = None, _EXPIRED
        with self._lock:
            if request.request_id in self._seen:
                return _ACKS[self._seen[request.request_id]]
            if self._outdated(request):
                return "stale"
            if self._told.called_off(request.request_id):  # by a pong that overtook it
                self._refuse_unseen(request.request_id)
                return _ACKS[self._seen[request.request_id]]
            now = self._clock()
            arrival = arrival or _Arrival(now, now)
            since = self._sent_since(request, arrival)
            taken = None if since is None else _Taken(request, since)
            if taken is None:
                pass
            elif self._too_old(taken, REQUEST_TTL_S):
                if taken.since < arrival.since and not self._clock_told:
                    expired = _EXPIRED_BY_STAMP
                self._refuse_unseen(request.request_id)
                self._note_number(request.request_id)
                self._call_off("superseded")  # too late itself, but RIS has left the order that is searched for
            else:
                self._newest_ticks = request.ticks
                self._note_number(request.request_id)
                self._keep_order()
                if not self._enabled:
                    return "disabled"
                if self._paused:
                    return "paused"
                if self._blocked:
                    return "busy"
                self._remember(request.request_id, _Past.MAY_HAVE_OPENED)
                if self._running is not None:
                    self._call_off("superseded")
                    self._waiting = taken
                    return "accepted"
                control = self._begin(taken)
        if taken is None:
            return self._refuse_bad(packet, _UNKNOWN_AGE)
        if control is None:
            self._notify(ReceiverEvent("rejected", request, message=expired))
            return "stale"
        self._spawn(lambda: self._work(taken, control))
        return "accepted"

    def _outdated(self, request: SearchRequest) -> bool:
        """Under the lock: is this about an order RIS has left?"""
        origin = origin_of(request.request_id)
        if origin is not None and origin.sender in self._newest_numbers:
            if origin.sender != next(reversed(self._newest_numbers)):
                return True  # the right PC has been restarted since
            return origin.number < self._newest_numbers[origin.sender]
        # A sender not heard of yet, or none given: only the time tells. A newest time that the right PC
        # has not even reached now is from before its clock was set back
        return request.ticks < self._newest_ticks <= self._latest_stamp()

    def _note_number(self, request_id: str) -> None:
        """Under the lock: nothing older than this request is wanted any more."""
        origin = origin_of(request_id)
        if origin is None:
            return
        newest = self._newest_numbers
        if origin.sender not in newest:
            newest[origin.sender] = origin.number
            while len(newest) > _REMEMBERED_SENDERS:
                newest.popitem(last=False)
        elif origin.number > newest[origin.sender]:
            newest[origin.sender] = origin.number
        else:
            return
        self._keep_order()

    def _keep_order(self) -> None:
        """Under the lock, but this only hands it over."""
        if self._order is not None:
            done = tuple(islice(reversed(self._seen), KEPT_IDS))[::-1]
            told = self._told
            self._order.save(NewestSearch(
                self._newest_ticks, tuple(self._newest_numbers.items()), done,
                told.sender, told.upto, tuple(sorted(told.wanted)),
            ))

    def _begin(self, taken: _Taken) -> SearchControl:
        """Under the lock: this is now the running one."""
        self._running = taken.request
        self._control = SearchControl(self._lock, lambda: self._too_old(taken, OPEN_TTL_S))
        return self._control

    def _refuse_unseen(self, rid: str) -> None:
        """Under the lock: an id that is not remembered is not wanted any more. Once ids had to be
        forgotten, this may be one of them, so nobody can say that it never opened anything."""
        self._remember(rid, _Past.UNKNOWN if self._forgot else _Past.NOT_OPENED)

    def _remember(self, rid: str, past: _Past) -> None:
        """Under the lock: this id has had its turn, also for the next run of the program. Not called for one
        that was only refused for now, for example as "busy": it may be sent again."""
        new = rid not in self._seen
        self._seen[rid] = past
        self._seen.move_to_end(rid)
        while len(self._seen) > _REMEMBERED_IDS:
            self._seen.popitem(last=False)
            self._forgot = True
        if new:
            self._keep_order()

    def _skip_clipboard(self) -> None:
        """Whatever is on the clipboard now was not meant for this moment."""
        sequence = self._read_sequence()
        try:
            rid = request_id_of(self._read_clipboard())
        except OSError:
            rid = ""
        with self._lock:
            self._clip_seq, self._looked = sequence, self._clock()
            if rid and rid not in self._seen:
                self._refuse_unseen(rid)

    # --- worker ---
    def _work(self, taken: _Taken, control: SearchControl) -> None:
        while True:
            request = taken.request
            with self._lock:
                late = not control.cancelled and self._too_old(taken, REQUEST_TTL_S)
                if late:  # it had to wait for the search before it, or this thread was held up
                    control.cancelled = True
                    self._remember(request.request_id, _Past.NOT_OPENED)
            if late:
                self._notify(ReceiverEvent("rejected", request, message=_EXPIRED))
            else:
                self._search_for(request, control)
            with self._lock:
                following, self._waiting = self._waiting, None
                if following is None:
                    self._running = None
                    return  # from here on the next request starts a new worker
                taken, control = following, self._begin(following)

    def _search_for(self, request: SearchRequest, control: SearchControl) -> None:
        self._notify(ReceiverEvent("started", request))
        try:
            outcome = self._run(request, control)
        except Exception as exc:
            outcome = SearchOutcome("failed", f"叫片程式錯誤（{type(exc).__name__}）。", safe_to_continue=False)
        with self._lock:
            if outcome.status == "superseded" and not control.opening:
                self._remember(request.request_id, _Past.NOT_OPENED)
                if control.late and not control.cancelled and not control.only_find:
                    # RIS may still show this order, so this is said like any other failure
                    outcome = replace(outcome, status="failed", summary=_EXPIRED_UNOPENED)
            if not outcome.safe_to_continue:
                # A human has to look at SecurView before anything else is clicked
                self._enabled = False
                self._drop_waiting()
        self._tell_dropped()
        # Still the running one: a request that arrives now waits for this worker
        self._notify(ReceiverEvent("finished", request, outcome))
