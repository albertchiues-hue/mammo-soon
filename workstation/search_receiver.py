"""Takes search requests from COM and the clipboard and runs them one at a time.

Both routes share one lock and one memory of request ids, so a request that arrives twice
(a lost COM reply followed by the clipboard fallback) is searched once. They also share the time
of the newest message, so an older order still on the clipboard cannot replace a newer one.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Callable, NamedTuple

from workstation.clipboard_win import clipboard_sequence, get_clipboard_text
from workstation.local_search import SearchOutcome
from workstation.search_packet import (
    MAX_CLOCK_SKEW_TICKS,
    SEARCH_PREFIX,
    PacketError,
    SearchRequest,
    decode_request,
    request_id_of,
    utc_ticks,
)

_REMEMBERED_IDS = 256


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

    def __call__(self) -> bool:
        return self.cancelled

    def begin_opening(self) -> bool:
        with self._lock:
            if self.cancelled:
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
    ) -> None:
        self._run = run
        self._notify = notify
        self._read_clipboard = read_clipboard
        self._read_sequence = read_sequence
        self._spawn = spawn
        self._lock = threading.Lock()
        self._enabled = False
        self._paused = False
        self._blocked = False
        self._running: SearchRequest | None = None
        self._waiting: SearchRequest | None = None
        self._control = SearchControl(self._lock)  # of the running search; every search has its own
        # Kept while receiving is off: an older order may still arrive after it is on again
        self._newest_ticks = 0
        # False: this request has certainly not opened anything and will not
        self._seen: OrderedDict[str, bool] = OrderedDict()
        self._last_bad = ""
        self._clip_seq = 0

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

    def _call_off(self) -> None:
        """Under the lock: the waiting request is dropped and the running search ends early."""
        self._drop_waiting()
        self._control.cancelled = True

    def _drop_waiting(self) -> None:
        dropped, self._waiting = self._waiting, None
        if dropped is not None:
            self._remember(dropped.request_id, False)

    # --- requests ---
    def submit(self, packet: str) -> str:
        """A request from COM. Never blocks; returns the search_ack status."""
        return self._take(packet)

    def cancel(self, request_id: str) -> str:
        """RIS left this order without a new one to open. Never blocks; returns the cancel_ack status:

        "cancelled"  it had not clicked on the patient yet and will not
        "unknown"    it never got that far, or never arrived
        "opening"    too late: it is clicking, or checking the images it just opened
        "finished"   too late: the search is over

        Only after the first two may the right PC send the same order again by itself.
        """
        with self._lock:
            if self._waiting is not None and self._waiting.request_id == request_id:
                self._drop_waiting()
                return "cancelled"
            if self._running is not None and self._running.request_id == request_id:
                self._control.cancelled = True  # between the two clicks this still stops the second
                if self._control.opening:
                    return "opening"
                self._remember(request_id, False)
                return "cancelled"
            if self._seen.get(request_id, False):
                return "finished"
            self._remember(request_id, False)  # a late copy from the clipboard is not wanted
            return "unknown"

    def poll_clipboard(self) -> None:
        """Call regularly from one thread while enabled."""
        if not self._enabled or self._paused or self._blocked:
            return
        sequence = self._read_sequence()
        if not sequence or sequence == self._clip_seq:
            return
        try:
            text = self._read_clipboard()
        except OSError:
            return  # in use by another program; looked at again next time
        self._clip_seq = sequence
        if text.startswith(SEARCH_PREFIX):
            self._take(text)

    def _take(self, packet: str) -> str:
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

        with self._lock:
            if request.request_id in self._seen:
                return "duplicate"
            # A newest time that could not even be accepted now is from before the clock was set back
            if request.ticks < self._newest_ticks <= utc_ticks() + MAX_CLOCK_SKEW_TICKS:
                return "stale"
            self._newest_ticks = request.ticks
            if not self._enabled:
                return "disabled"
            if self._paused:
                return "paused"
            if self._blocked:
                return "busy"
            self._remember(request.request_id, True)
            if self._running is not None:
                self._call_off()
                self._waiting = request
                return "accepted"
            control = self._begin(request)
        self._spawn(lambda: self._work(request, control))
        return "accepted"

    def _begin(self, request: SearchRequest) -> SearchControl:
        """Under the lock: `request` is now the running one."""
        self._running, self._control = request, SearchControl(self._lock)
        return self._control

    def _remember(self, rid: str, may_open: bool) -> None:
        self._seen[rid] = may_open
        self._seen.move_to_end(rid)
        while len(self._seen) > _REMEMBERED_IDS:
            self._seen.popitem(last=False)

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
                self._remember(rid, False)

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
                    self._remember(request.request_id, False)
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
