"""Ask the left workstation to open the images of the mammography order just opened in RIS.

COM is tried first and leaves the clipboard alone. If no workstation listens there, or it does
not answer "accepted", the same request (same id) goes through the shared clipboard, as
tools/RisSearchSender.ps1 did. The workstation ignores an id it already has, so a lost COM
reply does not search twice.

A request is only sent while RIS shows its order, and called off when RIS leaves it, also for the
next mammography order: that one may never reach the workstation to replace it. Text on the
clipboard is not a receipt: nobody answers there, so the status then says that the workstation has
not confirmed anything. The same goes for a COM message whose reply is lost: the workstation may
have it, so it is remembered and called off like an accepted one.

Once a request has been on the clipboard, if only for a moment, nobody can list who has it. No answer of
one workstation, except that it is opening the images, says anything about the others then: that request
is never certainly over, and nothing is sent under a new id for its order unless the user asks.

The same order never has two examination dates. When RIS shows another one, nothing is sent for it: that is
a data anomaly for a person to look into.

That images may still appear for an order RIS has left is kept as a warning until the user has
acknowledged it, see ImageRequestService.warnings.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, NamedTuple, Protocol

from app.ris_orders import OrderWatcher, RisOrder, confirm_row, nothing_open
from bridge import mammo_ris_inject
from workstation import clipboard_win
from workstation.search_packet import SearchRequest, encode_request, may_still_open, request_id_of
from workstation.serial_link import NOT_TAKEN, REFUSED, SearchSendResult


class Clipboard(Protocol):
    def sequence(self) -> int: ...
    def replace(self, text: str, expected_seq: int, cancelled: Callable[[], bool]) -> int: ...
    def clear_if(self, text: str, expected_seq: int) -> int: ...


class WindowsClipboard:
    def sequence(self) -> int:
        return clipboard_win.clipboard_sequence()

    def replace(self, text: str, expected_seq: int, cancelled: Callable[[], bool]) -> int:
        return clipboard_win.replace_clipboard_text(text, expected_seq, cancelled)

    def clear_if(self, text: str, expected_seq: int) -> int:
        return clipboard_win.clear_clipboard_if(text, expected_seq)


@dataclass(frozen=True)
class Delivery:
    status: str  # "com" | "clipboard" | "waiting" | "failed"
    reason: str = ""
    uncertain: bool = False  # failed, but the workstation may have it all the same

    @property
    def sent(self) -> bool:
        return self.status in ("com", "clipboard")


class _Handed(NamedTuple):
    order: RisOrder
    at: float
    by_clipboard: bool  # it has been there, so any workstation may have it, whatever COM says


# Answers to a cancel that prove that no images were opened. "unknown" is not one: a workstation
# that has been restarted does not know what it did before
_NOT_OPENED = frozenset({"cancelled", "not_received"})
_UNCONFIRMED = "左機未確認取消，可能仍會開啟上一筆影像，請核對左機病人"
_OPENING = "取消時左機已開始開啟上一筆影像，請核對左機病人"
_STILL_ON_CLIPBOARD = "叫片仍留在剪貼簿，左機可能仍會開啟上一筆影像，請核對左機病人"
_LEFT_ORDER = "無法確認 RIS 仍是同一筆檢單"
_ASK_AGAIN = "左機已略過這次叫片。叫片曾放上剪貼簿，不會自動重送；仍需影像請按「重送目前檢單」"
_TWO_DATES = "資料異常：同一檢單出現不同檢查日期，未換片，請人工檢查 RIS"


# Longer than this ago RIS may have moved on: read it once more before sending
_READING_IS_OLD_S = 0.3


def _same(a: RisOrder, b: RisOrder) -> bool:
    """RIS may have been restarted or completed the name; that does not make it another order."""
    return (a.key, a.study_date) == (b.key, b.study_date)


class ImageRequester:
    """Delivers one request at a time; used from a single thread.

    `consumed(seq)` tells whether this app has already looked at clipboard change number `seq`
    (a report from the workstation may be in it): True, False, or None when the app does not
    watch the clipboard, in which case a change is left alone for `settle_s` first.
    """

    def __init__(
        self,
        send_com: Callable[[str], SearchSendResult],
        consumed: Callable[[int], bool | None],
        clipboard: Clipboard | None = None,
        *,
        cancel_com: Callable[[str, bool], str] = lambda _request_id, _by_clipboard: "no_listener",
        give_up_s: float = 15.0,
        clear_after_s: float = 30.0,
        settle_s: float = 2.0,
        retry_s: float = 0.25,
    ) -> None:
        self._send_com = send_com
        self._consumed = consumed
        self._cancel_com = cancel_com
        self._clipboard = clipboard if clipboard is not None else WindowsClipboard()
        self._give_up_s = give_up_s
        self._clear_after_s = clear_after_s
        self._settle_s = settle_s
        self._retry_s = retry_s
        self._request: SearchRequest | None = None
        self._order: RisOrder | None = None  # what the pending request is for
        # Requests a workstation may have taken and when, the latest last, until RIS leaves the order.
        # All are for the order of the last request()
        self._handed: dict[str, _Handed] = {}
        self.cancel_warning = ""  # what the user has to know after the last request() or cancel()
        self._deadline: float | None = None
        self._reason = ""
        self._next_try = 0.0
        self._own: tuple[str, int, float] | None = None  # our clipboard text, its sequence, when to clear
        self._own_order: RisOrder | None = None
        self._emptied = 0  # the sequence number we left when we cleared it: nothing to read there
        self._foreign: tuple[int, float] | None = None   # a sequence number and when it was first seen

    @property
    def pending(self) -> bool:
        return self._request is not None

    def is_for(self, order: RisOrder) -> bool:
        """Is the pending request for `order`?"""
        return self._order is not None and _same(self._order, order)

    def request(self, order: RisOrder, now: float | None = None) -> None:
        """Start delivering `order`; an older undelivered request is dropped.

        What the workstation may still have for another order is taken back and called off first: the
        new request may never get there to replace it. See `cancel_warning` afterwards."""
        self.cancel_warning = ""
        if self._own_order is not None and not _same(self._own_order, order):
            self.clear_own()
        self._call_off([rid for rid, handed in self._handed.items() if not _same(handed.order, order)], now)
        self._request = SearchRequest.create(order.patient_id, order.accession, order.study_date)
        self._order = order
        self._deadline = None
        self._reason = ""
        self._next_try = 0.0

    def cancel(self, now: float | None = None) -> bool:
        """RIS moved on to something without images to open, or requests were switched off. A search
        that has not opened the images yet is called off.

        True when the order is known not to have opened anything: its request was still waiting here,
        or the workstation says so. Text left on the clipboard proves nothing either way; that
        order is not sent again by itself. `cancel_warning` tells whether images of the order may
        still appear on the workstation.
        """
        anything = self._request is not None or bool(self._handed)
        self._request = self._order = None
        self.cancel_warning = ""
        self.clear_own()
        answers = self._call_off(list(self._handed), now)
        return anything and all(answer in _NOT_OPENED for answer in answers)

    def _call_off(self, request_ids: list[str], now: float | None) -> list[str]:
        answers = []
        for rid in reversed(request_ids):
            handed = self._handed[rid]
            try:
                answer = self._cancel_com(rid, handed.by_clipboard)
            except Exception:
                answer = "error"
            if handed.by_clipboard and answer != "opening":
                answer = "unknown"  # whoever answered speaks for itself only
            del self._handed[rid]
            answers.append(answer)
            if answer == "opening":
                self.cancel_warning = _OPENING
            elif answer in _NOT_OPENED or answer == "finished":
                continue
            elif now is None or may_still_open(now - handed.at):
                self.cancel_warning = self.cancel_warning or _UNCONFIRMED
        return answers

    def step(
        self, now: float, *, on_screen: bool = True, stopped: Callable[[], bool] = lambda: False
    ) -> Delivery | None:
        """Deliver or retry what is pending and take back an old clipboard text. None: nothing to say.

        Nothing is sent unless RIS shows the order right now (`on_screen`), once `stopped()`, or
        after the time to give up, however the order is doing by then.
        """
        if self._own is not None and now >= self._own[2]:
            self.clear_own()
        request, order = self._request, self._order
        if request is None or order is None or now < self._next_try or stopped():
            return None
        if self._deadline is None:
            self._deadline = now + self._give_up_s
        if now >= self._deadline:
            self._request = self._order = None
            reason = self._reason if on_screen and self._reason else _LEFT_ORDER
            # Also when only an earlier request for this order may have arrived
            return Delivery("failed", reason, uncertain=bool(self._handed))
        if not on_screen:
            return None
        # Same id on every attempt and both routes, stamped with the current time
        packet = encode_request(request)
        try:
            com = self._send_com(packet)
        except Exception:
            com = SearchSendResult("error", uncertain=True)  # nobody knows how far it got
        # Earlier ones for this order stay remembered: another port may have them
        settled = com.status in NOT_TAKEN and not com.uncertain
        handed = self._handed.get(request.request_id)
        if settled:
            if handed is not None and not handed.by_clipboard:
                del self._handed[request.request_id]
        elif com.uncertain or com.status not in REFUSED | {"no_listener"}:
            self._hand_over(request.request_id, order, now)
        if com.ok:
            delivery = Delivery("com")
            self.clear_own()  # an earlier order that nobody has read
        elif stopped():
            return None
        elif com.status == "stale":
            # This app was restarted with the clock set back, or the message was held up on its way; the
            # next attempt is stamped later
            delivery = Delivery("waiting", "左機已收到較新的叫片，或這次叫片已逾時")
        elif com.status == "cancelled":
            # It gave this id up without opening anything, for example because the report window was
            # opened, and will not take it by clipboard either. RIS still shows the order: a new one,
            # which another workstation that has the earlier one from the clipboard would take as well
            if any(h.by_clipboard for h in self._handed.values()):
                self._request = self._order = None
                return Delivery("failed", _ASK_AGAIN, uncertain=True)
            if settled:
                self._request = SearchRequest.create(order.patient_id, order.accession, order.study_date)
            delivery = Delivery("waiting", "左機已略過這次叫片，重新傳送")
        else:
            delivery = self._by_clipboard(packet, order, now, com.status, stopped)
        if delivery.sent:
            self._request = self._order = None
            self._hand_over(request.request_id, order, now, delivery.status == "clipboard")
        elif stopped():
            return None
        else:
            self._reason = delivery.reason
            self._next_try = now + self._retry_s
        return delivery

    def _hand_over(self, request_id: str, order: RisOrder, now: float, by_clipboard: bool = False) -> None:
        self._handed = {rid: h for rid, h in self._handed.items() if may_still_open(now - h.at)}
        before = self._handed.pop(request_id, None)
        self._handed[request_id] = _Handed(order, now, by_clipboard or (before is not None and before.by_clipboard))

    def _by_clipboard(
        self, packet: str, order: RisOrder, now: float, com_status: str, stopped: Callable[[], bool]
    ) -> Delivery:
        try:
            seq = self._clipboard.sequence()
            if not seq:
                return Delivery("waiting", "無法讀取剪貼簿")
            if seq != self._emptied and (self._own is None or seq != self._own[1]):
                if self._foreign is None or self._foreign[0] != seq:
                    self._foreign = (seq, now)
                consumed = self._consumed(seq)
                if consumed is False or (consumed is None and now - self._foreign[1] < self._settle_s):
                    return Delivery("waiting", "剪貼簿有尚未處理的新內容")
            self._own = (packet, self._clipboard.replace(packet, seq, stopped), now + self._clear_after_s)
            self._own_order = order
        except clipboard_win.ClipboardOverwritten:
            self._hand_over(request_id_of(packet), order, now, by_clipboard=True)
            return Delivery("waiting", "剪貼簿剛更新")
        except clipboard_win.ClipboardChanged:
            return Delivery("waiting", "剪貼簿剛更新")
        except OSError:
            return Delivery("waiting", "剪貼簿忙碌")
        return Delivery("clipboard", com_status)

    @property
    def holds_clipboard(self) -> bool:
        return self._own is not None

    def clear_own(self) -> None:
        """Remove our text from the clipboard unless something else has been copied since."""
        if self._own is None:
            return
        text, seq, _ = self._own
        try:
            self._emptied = self._clipboard.clear_if(text, seq) or self._emptied
        except OSError:
            self._own = (text, seq, float("-inf"))  # busy; tried again at the next step
            return
        self._own = self._own_order = None


def no_com(_packet: str) -> SearchSendResult:
    return SearchSendResult("disabled")


_OFFLINE = "等待 RIS 連線"
_REMEMBERED_DATES = 5000


class ImageRequestService:
    """Background thread: read RIS, notice a new mammography order, deliver the request."""

    def __init__(
        self,
        requester: ImageRequester,
        on_status: Callable[[str, bool], None],
        *,
        read_row: Callable[[], Mapping[str, Any]] = mammo_ris_inject.read_worklist_row,
        read_session: Callable[[], str] = mammo_ris_inject.bridge_session,
        watcher: Callable[[], OrderWatcher] = OrderWatcher,
        poll_s: float = 0.6,
        busy_poll_s: float = 0.15,
        offline_poll_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`on_status(text, is_problem)` is called on the service thread, without patient data. The
        problems that must not be missed are in `warnings` too, until acknowledge()."""
        self._requester = requester
        self._on_status = on_status
        self._read_row = read_row
        self._read_session = read_session
        self._make_watcher = watcher
        self._poll_s = poll_s
        self._busy_poll_s = busy_poll_s
        self._offline_poll_s = offline_poll_s
        self._clock = clock
        self._watcher = watcher()
        self._again = threading.Event()
        self._stop: threading.Event | None = None
        self._last_status = ""
        self._dates: dict[tuple[str, str], str] = {}  # the first examination date of each order
        self._refused: tuple[str, str] | None = None  # the open order, if it has been said to have two
        self._warnings: tuple[str, ...] = ()
        self._warnings_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        # start() right after stop() must not leave two threads using the requester
        self._run_lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._stop is not None

    @property
    def warnings(self) -> tuple[str, ...]:
        """Every warning that images of an order RIS has left may still appear, or that an order has two
        examination dates, that the user has not acknowledged, the oldest first. Time alone never removes
        one: that a notification was put up does not mean that anybody has read it."""
        return self._warnings

    def acknowledge(self, count: int) -> None:
        """The user has confirmed the first `count` of `warnings`: those that were on the screen."""
        with self._warnings_lock:
            self._warnings = self._warnings[count:]

    def start(self) -> None:
        if self._stop is None:
            self._stop = threading.Event()
            self._again.clear()
            self._thread = threading.Thread(
                target=self._loop, args=(self._stop,), daemon=True, name="MammoImageRequest"
            )
            self._thread.start()

    def stop(self) -> None:
        """Only signals the thread, which sends nothing more and takes back what it can. COM has to
        stay open until wait_stopped()."""
        stop, self._stop = self._stop, None
        if stop is not None:
            stop.set()

    @property
    def finished(self) -> bool:
        """After stop(): the last search has been called off, or a warning says that nobody knows."""
        return self._thread is None or not self._thread.is_alive()

    def wait_stopped(self, timeout_s: float) -> bool:
        """After stop(): let the thread call off the last search and clear the clipboard. False when
        it is not done by then."""
        if self._thread is not None:
            self._thread.join(timeout_s)
        return self.finished

    def send_again(self) -> None:
        """Send the order that is open now, even if it was sent before or was open at the start."""
        self._again.set()

    def _loop(self, stop: threading.Event) -> None:
        with self._run_lock:
            self._watcher = self._make_watcher()
            self._last_status = ""
            self._refused = None
            wait = 0.0
            while not stop.wait(wait):
                try:
                    wait = self.poll(stop.is_set)
                except Exception as exc:
                    self._say(f"自動換片暫停（{type(exc).__name__}）", True)
                    wait = self._offline_poll_s
            try:
                self._requester.cancel(self._clock())
                warning = self._requester.cancel_warning
            except Exception:
                warning = _UNCONFIRMED
            for _ in range(10):  # another program may hold the clipboard just now
                if not self._requester.holds_clipboard:
                    break
                time.sleep(0.1)
                self._requester.clear_own()
            if self._requester.holds_clipboard:
                warning = warning or _STILL_ON_CLIPBOARD
            if warning:
                self._warn(warning)

    def _leave(self, text: str, now: float) -> None:
        """RIS shows nothing to open any more."""
        if self._requester.cancel(now):
            self._watcher.not_delivered()
        if self._requester.cancel_warning:
            self._warn(self._requester.cancel_warning)
        else:
            self._say(text, False)

    def _ask_for(self, order: RisOrder, now: float) -> None:
        self._requester.request(order, now)
        if self._requester.cancel_warning:  # at once, whatever becomes of the new request
            self._warn(self._requester.cancel_warning)

    def _has_two_dates(self, order: RisOrder) -> bool:
        """Has RIS shown this order with another examination date before? The first one counts."""
        # Under the screen's accession: the row may name the order by its PACS one now and then
        key = order.patient_id, order.screen_accession or order.accession
        first = self._dates.setdefault(key, order.study_date)
        while len(self._dates) > _REMEMBERED_DATES:
            del self._dates[next(iter(self._dates))]
        if first == order.study_date:
            self._refused = None
        return first != order.study_date

    def _refuse(self, order: RisOrder, was_to_be_sent: bool, asked_again: bool, now: float) -> None:
        """Nothing goes out for an order with two dates, and what did is called off."""
        if was_to_be_sent:
            self._watcher.not_delivered()
        if self._refused != order.key:
            self._refused = order.key
            if self._requester.cancel(now):
                self._watcher.not_delivered()
            if self._requester.cancel_warning:
                self._warn(self._requester.cancel_warning)
            self._warn(_TWO_DATES)
        elif asked_again:
            self._on_status(_TWO_DATES, True)

    def poll(self, stopped: Callable[[], bool] = lambda: False) -> float:
        """One round; returns how long to wait before the next."""
        watcher, requester = self._watcher, self._requester
        asked = self._clock()
        order, online, known = self._read()
        now = self._clock()
        if stopped():
            return 0.0  # switched off while RIS was answering
        again = self._again.is_set()
        if again:
            watcher.send_again()
        before = watcher.current
        ready = watcher.observe(order, asked, now, known=known)
        current = watcher.current
        settled = watcher.showing is not None  # confirmed since the last different or failed reading
        if settled and self._has_two_dates(current):
            self._again.clear()
            self._refuse(current, ready is not None, again, now)
        elif ready is not None:
            self._again.clear()
            self._ask_for(ready, now)
        elif before is not None and current is None:
            self._leave("RIS 目前沒有開啟檢單", now)
        elif settled and not current.is_mammography and (again or before != current):
            self._again.clear()
            self._leave("目前檢單不是乳攝，未換片", now)
        if self._clock() - now > _READING_IS_OLD_S:
            return 0.0  # nobody answered the cancel for a while

        on_screen = settled and requester.is_for(current)
        delivery = requester.step(now, on_screen=on_screen, stopped=stopped)
        if delivery is not None:
            self._report(delivery)
            if delivery.status == "failed" and not delivery.uncertain:
                watcher.not_delivered()
        elif not online:
            self._say(_OFFLINE, False)
        elif self._last_status in ("", _OFFLINE):
            self._say("等待 RIS 換單", False)
        if requester.pending or watcher.settling:
            return self._busy_poll_s
        return self._poll_s if online else self._offline_poll_s

    def _read(self) -> tuple[RisOrder | None, bool, bool]:
        """The order, whether RIS answered, and whether "no order" is certain."""
        try:
            session = self._read_session()
            row = self._read_row()
            if not session or self._read_session() != session:
                return None, True, False
            order = confirm_row(row, session)
            return order, True, order is not None or nothing_open(row)
        except Exception:
            return None, False, False

    def _report(self, delivery: Delivery) -> None:
        if delivery.status == "com":
            self._say("左機已接受叫片（序列線）", False)
        elif delivery.status == "clipboard":
            self._say("叫片已放上剪貼簿，左機尚未確認", False)
        elif delivery.uncertain:
            self._say(f"未能確認左機是否已換片，請核對左機病人：{delivery.reason}", True)
        elif delivery.status == "failed":
            self._say(f"未能通知左機換片：{delivery.reason}", True)
        else:
            self._say(f"等待傳送：{delivery.reason}", False)

    def _warn(self, text: str) -> None:
        """Kept first: the program may be quitting, and then nobody shows what on_status is told."""
        with self._warnings_lock:
            self._warnings += (text,)
        self._last_status = text
        self._on_status(text, True)

    def _say(self, text: str, problem: bool) -> None:
        if text != self._last_status:
            self._last_status = text
            self._on_status(text, problem)
