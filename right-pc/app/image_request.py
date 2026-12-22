"""Ask the left workstation to open the images of the mammography order just opened in RIS.

COM is tried first and leaves the clipboard alone. If no workstation listens there, or it does
not answer "accepted", the same request (same id) goes through the shared clipboard, as
tools/RisSearchSender.ps1 did. The workstation ignores an id it already has, so a lost COM
reply does not search twice.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

from app.ris_orders import OrderWatcher, RisOrder, confirm_row
from bridge import mammo_ris_inject
from workstation import clipboard_win
from workstation.search_packet import SearchRequest, encode_request
from workstation.serial_link import SearchSendResult


class Clipboard(Protocol):
    def sequence(self) -> int: ...
    def replace(self, text: str, expected_seq: int) -> int: ...
    def clear_if(self, text: str, expected_seq: int) -> bool: ...


class WindowsClipboard:
    def sequence(self) -> int:
        return clipboard_win.clipboard_sequence()

    def replace(self, text: str, expected_seq: int) -> int:
        return clipboard_win.replace_clipboard_text(text, expected_seq)

    def clear_if(self, text: str, expected_seq: int) -> bool:
        return clipboard_win.clear_clipboard_if(text, expected_seq)


@dataclass(frozen=True)
class Delivery:
    status: str  # "com" | "clipboard" | "waiting" | "failed"
    reason: str = ""

    @property
    def sent(self) -> bool:
        return self.status in ("com", "clipboard")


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
        give_up_s: float = 15.0,
        clear_after_s: float = 30.0,
        settle_s: float = 2.0,
        retry_s: float = 0.25,
    ) -> None:
        self._send_com = send_com
        self._consumed = consumed
        self._clipboard = clipboard if clipboard is not None else WindowsClipboard()
        self._give_up_s = give_up_s
        self._clear_after_s = clear_after_s
        self._settle_s = settle_s
        self._retry_s = retry_s
        self._request: SearchRequest | None = None
        self._deadline: float | None = None
        self._next_try = 0.0
        self._own: tuple[str, int, float] | None = None  # our clipboard text, its sequence, when to clear
        self._foreign: tuple[int, float] | None = None   # a sequence number and when it was first seen

    @property
    def pending(self) -> bool:
        return self._request is not None

    def request(self, order: RisOrder) -> None:
        """Start delivering `order`; an older undelivered request is dropped."""
        self._request = SearchRequest.create(order.patient_id, order.accession, order.study_date)
        self._deadline = None
        self._next_try = 0.0

    def cancel(self) -> bool:
        """RIS moved on to something without images to open. True when the workstation may not
        have received the last request: it was still waiting, or still on the clipboard."""
        undelivered = self._request is not None or self._own is not None
        self._request = None
        self.clear_own()
        return undelivered

    def step(self, now: float) -> Delivery | None:
        """Deliver or retry what is pending and take back an old clipboard text. None: nothing to say."""
        if self._own is not None and now >= self._own[2]:
            self.clear_own()
        request = self._request
        if request is None or now < self._next_try:
            return None
        if self._deadline is None:
            self._deadline = now + self._give_up_s
        # Same id on every attempt and both routes, stamped with the current time
        packet = encode_request(request)
        com = self._send_com(packet)
        delivery = Delivery("com") if com.ok else self._by_clipboard(packet, now, com.status)
        if delivery.sent:
            self._request = None
        elif now >= self._deadline:
            self._request = None
            return Delivery("failed", delivery.reason)
        else:
            self._next_try = now + self._retry_s
        return delivery

    def _by_clipboard(self, packet: str, now: float, com_status: str) -> Delivery:
        try:
            seq = self._clipboard.sequence()
            if not seq:
                return Delivery("waiting", "無法讀取剪貼簿")
            if self._own is None or seq != self._own[1]:
                if self._foreign is None or self._foreign[0] != seq:
                    self._foreign = (seq, now)
                consumed = self._consumed(seq)
                if consumed is False or (consumed is None and now - self._foreign[1] < self._settle_s):
                    return Delivery("waiting", "剪貼簿有尚未處理的新內容")
            self._own = (packet, self._clipboard.replace(packet, seq), now + self._clear_after_s)
        except clipboard_win.ClipboardChanged:
            return Delivery("waiting", "剪貼簿剛更新")
        except OSError:
            return Delivery("waiting", "剪貼簿忙碌")
        return Delivery("clipboard", com_status)

    def clear_own(self) -> None:
        """Remove our text from the clipboard unless something else has been copied since."""
        if self._own is None:
            return
        text, seq, _ = self._own
        try:
            self._clipboard.clear_if(text, seq)
        except OSError:
            return  # busy; tried again at the next step
        self._own = None


def no_com(_packet: str) -> SearchSendResult:
    return SearchSendResult("disabled")


_OFFLINE = "等待 RIS 連線"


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
    ) -> None:
        """`on_status(text, is_problem)` is called on the service thread, without patient data."""
        self._requester = requester
        self._on_status = on_status
        self._read_row = read_row
        self._read_session = read_session
        self._make_watcher = watcher
        self._poll_s = poll_s
        self._busy_poll_s = busy_poll_s
        self._offline_poll_s = offline_poll_s
        self._watcher = watcher()
        self._again = threading.Event()
        self._stop: threading.Event | None = None
        self._last_status = ""
        self._thread: threading.Thread | None = None
        # start() right after stop() must not leave two threads using the requester
        self._run_lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._stop is not None

    def start(self) -> None:
        if self._stop is None:
            self._stop = threading.Event()
            self._again.clear()
            self._thread = threading.Thread(
                target=self._loop, args=(self._stop,), daemon=True, name="MammoImageRequest"
            )
            self._thread.start()

    def stop(self) -> None:
        """Only signals the thread, which takes back our clipboard text on its way out."""
        stop, self._stop = self._stop, None
        if stop is not None:
            stop.set()

    def wait_stopped(self, timeout_s: float) -> None:
        """After stop() and after the windows are gone: let the thread clear the clipboard."""
        if self._thread is not None:
            self._thread.join(timeout_s)

    def send_again(self) -> None:
        """Send the order that is open now, even if it was sent before or was open at the start."""
        self._again.set()

    def _loop(self, stop: threading.Event) -> None:
        with self._run_lock:
            self._watcher = self._make_watcher()
            self._last_status = ""
            wait = 0.0
            while not stop.wait(wait):
                try:
                    wait = self.poll(time.monotonic())
                except Exception as exc:
                    self._say(f"自動換片暫停（{type(exc).__name__}）", True)
                    wait = self._offline_poll_s
            self._requester.cancel()

    def poll(self, now: float) -> float:
        """One round; returns how long to wait before the next."""
        watcher, requester = self._watcher, self._requester
        order, online = self._read()
        again = self._again.is_set()
        if again:
            watcher.send_again()
        before = watcher.current
        ready = watcher.observe(order, now)
        current = watcher.current
        settled = current is not None and order == current
        if ready is not None:
            self._again.clear()
            requester.request(ready)
        elif settled and not current.is_mammography and (again or before != current):
            self._again.clear()
            if requester.cancel():
                watcher.not_delivered()
            self._say("目前檢單不是乳攝，未換片", False)

        delivery = requester.step(now)
        if delivery is not None:
            self._report(delivery)
            if delivery.status == "failed":
                watcher.not_delivered()
        elif not online:
            self._say(_OFFLINE, False)
        elif self._last_status in ("", _OFFLINE):
            self._say("等待 RIS 換單", False)
        if requester.pending or watcher.settling:
            return self._busy_poll_s
        return self._poll_s if online else self._offline_poll_s

    def _read(self) -> tuple[RisOrder | None, bool]:
        try:
            session = self._read_session()
            row = self._read_row()
            if not session or self._read_session() != session:
                return None, True
            return confirm_row(row, session), True
        except Exception:
            return None, False

    def _report(self, delivery: Delivery) -> None:
        if delivery.status == "com":
            self._say("已透過序列線通知左機換片", False)
        elif delivery.status == "clipboard":
            self._say("已透過剪貼簿通知左機換片", False)
        elif delivery.status == "failed":
            self._say(f"未能通知左機換片：{delivery.reason}", True)
        else:
            self._say(f"等待傳送：{delivery.reason}", False)

    def _say(self, text: str, problem: bool) -> None:
        if text != self._last_status:
            self._last_status = text
            self._on_status(text, problem)
