"""What the workstation program tells the right PC when asked over COM, and what it reports by itself.

The right PC may only ask, or make this side more careful. Nothing here switches receiving or opening on,
touches SecurView, or changes staged findings.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable, NamedTuple

Reply = Callable[..., None]

# How long a result is still worth telling: after that the right PC has long moved on
_RESULT_KEPT_S = 120.0
RESULT_RETRY_S = 2.0
_RESULT_ANSWER_S = 0.8


def _spawn(work: Callable[[], None], name: str) -> None:
    threading.Thread(target=work, daemon=True, name=name).start()


class Entry(NamedTuple):
    """The report window as it was a moment ago. Plain values, so that any thread may read them."""

    staged: int = 0  # findings that have not been sent
    open: bool = False  # the window is in use
    patient_id: str = ""  # whose the staged findings are, "" when not known


def answer_status(entry: Callable[[], Entry]) -> Callable[[dict[str, Any], Reply], None]:
    """"status": are there findings here that have not been sent?"""

    def answer(_msg: dict[str, Any], reply: Reply) -> None:
        now = entry()
        reply(status="ok", staged=now.staged, open=now.open, pid=now.patient_id if now.staged else "")

    return answer


# ---------------------------------------------------------------- whose images are on the screen


def same_chart_number(a: str, b: str) -> bool | None:
    """None: they differ only in leading zeros or hyphens, which proves nothing either way."""
    a, b = a.strip().upper(), b.strip().upper()
    if a == b:
        return True
    a, b = (value.replace("-", "").lstrip("0") for value in (a, b))
    return None if a == b else False


def compare_screen(expected: str, labelled: list[str], other_numbers: list[str]) -> str:
    """"match", "mismatch" or "unsure", from the chart numbers read on all monitors.

    A number without a label may be anything, so it can confirm the patient but not contradict."""
    if not expected.strip():
        return "unsure"
    found = [same_chart_number(expected, number) for number in labelled]
    if found:
        return "match" if all(found) else "mismatch" if all(same is False for same in found) else "unsure"
    return "match" if any(same_chart_number(expected, number) is True for number in other_numbers) else "unsure"


def read_chart_numbers(config: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The chart numbers on all monitors: those with a label, and other numbers that might be one."""
    from workstation import ocr_engine as ocr

    engine, labelled, others = ocr.OcrEngine.get_instance(), [], []
    for monitor in ocr.get_monitors():
        boxes = ocr.read_monitor(monitor, engine, int(config.get("det_max_dim", 1600)))
        with_label = ocr.parse_pid_candidates_from_boxes(boxes, labeled_only=True)
        labelled += with_label
        others += [n for n in ocr.parse_pid_candidates_from_boxes(boxes) if n not in with_label]
    return labelled, others


def answer_screen(
    read: Callable[[], tuple[list[str], list[str]]],
    in_the_way: Callable[[], bool],
    spawn: Callable[[Callable[[], None], str], None] = _spawn,
) -> Callable[[dict[str, Any], Reply], None]:
    """"screen": is this the patient whose images are on the screen? Only looks, never clicks.

    `in_the_way`: our own window, which shows a chart number too, or a search that changes the screen."""
    working = threading.Lock()

    def answer(msg: dict[str, Any], reply: Reply) -> None:
        expected = str(msg.get("pid") or "")

        def work() -> None:
            status = "unsure"
            try:
                if not in_the_way():
                    status = compare_screen(expected, *read())
                    if in_the_way():
                        status = "unsure"
            except Exception:
                status = "unsure"
            finally:
                working.release()
            reply(status=status)

        if not working.acquire(blocking=False):
            reply(status="unsure")  # still reading for an earlier question
            return
        try:
            spawn(work, "MammoScreenCheck")
        except Exception:
            working.release()
            raise

    return answer


# ---------------------------------------------------------------- results of searches


class _Result(NamedTuple):
    request_id: str
    status: str
    check_images: bool
    since: float


class ResultReporter:
    """Tells the right PC how each search ended, again and again until it has heard it.

    `ask` and `knows` are WorkstationComLink's. Only the id and code words go out, never what was read on the
    screen. There is a thread only while a right PC is there that can be told."""

    def __init__(
        self,
        ask: Callable[..., dict[str, Any] | None],
        knows: Callable[[str], bool],
        *,
        spawn: Callable[[Callable[[], None], str], None] = _spawn,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ask = ask
        self._knows = knows
        self._spawn = spawn
        self._clock = clock
        self._lock = threading.Condition()
        self._results: deque[_Result] = deque(maxlen=8)
        self._working = False

    def report(self, request_id: str, status: str, check_images: bool = False) -> None:
        """`status`: "opened", "found", "failed", "superseded", "cancelled" or "expired". `check_images`: a
        person has to look at SecurView. Call retry() from time to time afterwards."""
        with self._lock:
            self._results.append(_Result(request_id, status, check_images, self._clock()))
        self.retry()

    def retry(self) -> bool:
        """Try again to tell what has not been heard yet. False when there is nothing left to tell."""
        knows = self._knows("result")
        with self._lock:
            while self._results and self._clock() - self._results[0].since > _RESULT_KEPT_S:
                self._results.popleft()
            if not self._results:
                return False
            if self._working or not knows:
                return True
            self._working = True
        self._spawn(self._work, "MammoSearchResult")
        return True

    def telling(self) -> bool:
        """Is there something left to tell, and somebody who may be hearing it now?"""
        self.retry()
        with self._lock:
            return self._working

    def wait(self, timeout_s: float) -> bool:
        """At the end of the program: until all has been told, or nobody answers, but no longer than this."""
        with self._lock:
            self._lock.wait_for(lambda: not self._working, timeout_s)
            return not self._results

    def _stopped(self) -> None:
        """Under the lock."""
        self._working = False
        self._lock.notify_all()

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._results:
                    self._stopped()
                    return
                result = self._results[0]
            answer = self._ask(
                "result", _RESULT_ANSWER_S, id=result.request_id, status=result.status, check=result.check_images
            )
            with self._lock:
                if answer is None:
                    self._stopped()
                    return
                if self._results and self._results[0] is result:
                    self._results.popleft()
