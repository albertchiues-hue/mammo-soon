"""Takes search requests from COM and the clipboard and runs them one at a time.

Both routes share one lock and one memory of request ids, so a request that arrives twice
(a lost COM reply followed by the clipboard fallback) is searched once. They also share the place of
the newest message, so an older order still on the clipboard cannot replace a newer one.

A clipboard text may be old when it is looked at: it waits there while findings are entered, and a
shared clipboard may deliver it late or again. It is not searched for once it is older than
REQUEST_TTL_S, counted from when it was first noticed here and, as soon as COM has shown how the clock
of the right PC relates to ours, from when it was stamped.
"""

from __future__ import annotations

import enum
import threading
import time
from collections import OrderedDict
from typing import Callable, NamedTuple

from workstation.clipboard_win import clipboard_sequence, get_clipboard_text
from workstation.local_search import SearchOutcome
from workstation.search_packet import (
    MAX_CLOCK_SKEW_TICKS,
    REQUEST_TTL_S,
    SEARCH_PREFIX,
    PacketError,
    SearchRequest,
    decode_request,
    origin_of,
    request_id_of,
    stamp_seconds,
    utc_ticks,
)

# Far more than one run of the program sees; after that nobody can say any more what never arrived
_REMEMBERED_IDS = 20_000
_REMEMBERED_SENDERS = 64
_EXPIRED = "叫片已逾時，未搜尋。若 RIS 仍停在該檢單，請在右機按「重送目前檢單」。"


class _Past(enum.Enum):
    """What is known about a request that was here before. The values are the answers to a cancel."""

    MAY_HAVE_OPENED = "finished"
    NOT_OPENED = "cancelled"  # certainly not, and it will not
    UNKNOWN = "unknown"  # refused from now on, but what became of it earlier is forgotten


_ACKS = {_Past.MAY_HAVE_OPENED: "duplicate", _Past.NOT_OPENED: "cancelled", _Past.UNKNOWN: "unknown"}


class ReceiverEvent(NamedTuple):
    kind: str  # "started" | "finished" | "rejected"
    request: SearchRequest | None = None
    outcome: SearchOutcome | None = None
    message: str = ""


class SearchControl:
    """What a running search has to ask. Calling it tells whether the search was called off.

    The search calls begin_opening() right before its first click on the patient row. That and
    calling off exclude each other, so a search reported as cancelled has not clicked and will not.
    """

    def __init__(self, lock: threading.Lock) -> None:
        self._lock = lock
        self.cancelled = False  # both are written with the lock held
        self.opening = False
        self.only_find = False  # the user changed "open the images" during this search; final too

    def __call__(self) -> bool:
        return self.cancelled

    def begin_opening(self) -> bool:
        with self._lock:
            if self.cancelled or self.only_find:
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
    ) -> None:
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
        self._waiting: SearchRequest | None = None
        self._control = SearchControl(self._lock)  # of the running search; every search has its own
        # Kept while receiving is off: an older order may still arrive after it is on again
        self._newest_ticks = 0
        # The newest request number of every sender; the last one is the right PC that is running now
        self._newest_numbers: OrderedDict[str, int] = OrderedDict()
        self._seen: OrderedDict[str, _Past] = OrderedDict()
        self._forgot = False  # an id had to be dropped from _seen
        self._last_bad = ""
        self._clip_seq = 0
        self._noticed = (0, 0.0)  # the latest clipboard change and when it was first noticed, by our clock
        # Our clock minus the right PC's, by the last COM message, which takes no time to arrive
        self._clock_offset: float | None = None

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

    def start(self) -> None:
        self._skip_clipboard()
        with self._lock:
            self._enabled = True

    def stop(self) -> None:
        """Take nothing more. A running search ends before opening images; nobody waits for it."""
        with self._lock:
            self._enabled = False
            self._call_off()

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

    def set_blocked(self, blocked: bool) -> None:
        """Blocked while findings are being entered or not sent yet: COM gets "busy", a clipboard
        request waits on the clipboard until that is over or the right PC takes it back."""
        with self._lock:
            self._blocked = blocked
            if blocked:
                self._call_off()

    def forbid_opening(self) -> None:
        """The search running now may only find the patient, whatever is allowed again later."""
        with self._lock:
            self._control.only_find = True

    def _call_off(self) -> None:
        """Under the lock: the waiting request is dropped and the running search ends early."""
        self._drop_waiting()
        self._control.cancelled = True
        if self._running is not None and not self._control.opening:
            self._remember(self._running.request_id, _Past.NOT_OPENED)

    def _drop_waiting(self) -> None:
        dropped, self._waiting = self._waiting, None
        if dropped is not None:
            self._remember(dropped.request_id, _Past.NOT_OPENED)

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
        with self._lock:
            if self._waiting is not None and self._waiting.request_id == request_id:
                self._drop_waiting()
                return "cancelled"
            if self._running is not None and self._running.request_id == request_id:
                self._control.cancelled = True  # between the two clicks this still stops the second
                if self._control.opening:
                    return "opening"
                self._remember(request_id, _Past.NOT_OPENED)
                return "cancelled"
            if request_id in self._seen:
                return self._seen[request_id].value
            self._refuse_unseen(request_id)  # a late copy from the clipboard is not wanted
            self._note_number(request_id)
            return "unknown" if self._forgot else "not_received"

    def poll_clipboard(self) -> None:
        """Call regularly from one thread while enabled."""
        if not self._enabled or self._paused:
            return
        sequence = self._read_sequence()
        if not sequence or sequence == self._clip_seq:
            return
        if sequence != self._noticed[0]:
            self._noticed = (sequence, self._clock())
        if self._blocked:
            return  # it waits, and grows older
        try:
            text = self._read_clipboard()
        except OSError:
            return  # in use by another program; looked at again next time
        self._clip_seq = sequence
        if text.startswith(SEARCH_PREFIX):
            self._take(text, self._noticed[1])

    def _take(self, packet: str, noticed: float | None = None) -> str:
        """`noticed`: since when it has been on the clipboard; None for a message that came by COM."""
        try:
            request = decode_request(packet)
        except PacketError as exc:
            if not self._enabled:
                return "disabled"
            # Reported once, not once per route. Its id is not marked as seen: a retry may be valid
            rid = request_id_of(packet)
            with self._lock:
                known = bool(rid) and rid == self._last_bad
                self._last_bad = rid
            if not known:
                self._notify(ReceiverEvent("rejected", message=str(exc)))
            return "invalid"

        control = None
        with self._lock:
            now, stamped = self._clock(), stamp_seconds(request)
            if noticed is None:
                self._clock_offset = now - stamped
            if request.request_id in self._seen:
                return _ACKS[self._seen[request.request_id]]
            if self._outdated(request):
                return "stale"
            age = 0.0 if noticed is None else now - noticed
            if noticed is not None and self._clock_offset is not None:
                age = max(age, now - stamped - self._clock_offset)
            expired = age > REQUEST_TTL_S
            if expired:
                self._refuse_unseen(request.request_id)
            else:
                self._newest_ticks = request.ticks
                self._note_number(request.request_id)
                if not self._enabled:
                    return "disabled"
                if self._paused:
                    return "paused"
                if self._blocked:
                    return "busy"
                self._remember(request.request_id, _Past.MAY_HAVE_OPENED)
                if self._running is not None:
                    self._call_off()
                    self._waiting = request
                    return "accepted"
                control = self._begin(request)
        if control is None:
            self._notify(ReceiverEvent("rejected", message=_EXPIRED))
            return "stale"
        self._spawn(lambda: self._work(request, control))
        return "accepted"

    def _outdated(self, request: SearchRequest) -> bool:
        """Under the lock: is this about an order RIS has left?"""
        origin = origin_of(request.request_id)
        if origin is not None and origin.sender in self._newest_numbers:
            if origin.sender != next(reversed(self._newest_numbers)):
                return True  # the right PC has been restarted since
            return origin.number < self._newest_numbers[origin.sender]
        # A sender not heard of yet, or none given: only the time tells. A newest time that could not
        # even be accepted now is from before the clock was set back
        return request.ticks < self._newest_ticks <= utc_ticks() + MAX_CLOCK_SKEW_TICKS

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

    def _begin(self, request: SearchRequest) -> SearchControl:
        """Under the lock: `request` is now the running one."""
        self._running, self._control = request, SearchControl(self._lock)
        return self._control

    def _refuse_unseen(self, rid: str) -> None:
        """Under the lock: an id that is not remembered is not wanted any more. Once ids had to be
        forgotten, this may be one of them, so nobody can say that it never opened anything."""
        self._remember(rid, _Past.UNKNOWN if self._forgot else _Past.NOT_OPENED)

    def _remember(self, rid: str, past: _Past) -> None:
        self._seen[rid] = past
        self._seen.move_to_end(rid)
        while len(self._seen) > _REMEMBERED_IDS:
            self._seen.popitem(last=False)
            self._forgot = True

    def _skip_clipboard(self) -> None:
        """Whatever is on the clipboard now was not meant for this moment."""
        sequence = self._read_sequence()
        try:
            rid = request_id_of(self._read_clipboard())
        except OSError:
            rid = ""
        with self._lock:
            self._clip_seq = sequence
            if rid and rid not in self._seen:
                self._refuse_unseen(rid)

    # --- worker ---
    def _work(self, request: SearchRequest, control: SearchControl) -> None:
        while True:
            self._notify(ReceiverEvent("started", request))
            try:
                outcome = self._run(request, control)
            except Exception as exc:
                outcome = SearchOutcome("failed", f"叫片程式錯誤（{type(exc).__name__}）。", safe_to_continue=False)
            with self._lock:
                if outcome.status == "superseded" and not control.opening:
                    self._remember(request.request_id, _Past.NOT_OPENED)
                if not outcome.safe_to_continue:
                    # A human has to look at SecurView before anything else is clicked
                    self._enabled = False
                    self._drop_waiting()
            # Still the running one: a request that arrives now waits for this worker
            self._notify(ReceiverEvent("finished", request, outcome))
            with self._lock:
                following, self._waiting = self._waiting, None
                if following is None:
                    self._running = None
                    return  # from here on the next request starts a new worker
                request, control = following, self._begin(following)
