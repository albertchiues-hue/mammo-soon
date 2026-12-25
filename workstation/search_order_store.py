"""Keeps the place of the newest search across a restart of the workstation program.

Without it a restarted program would take an older order that is still on the shared clipboard for new, search
once more for the newest one, or search for one that the right PC has called off before it arrived. The file holds
stamps, the random names of recent right-PC runs, the ids of the latest searches that have had their turn, and what
the right PC has said last about the searches it wants: a number and ids, never a chart number or an accession.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

from workstation.search_calibration import local_folder

_VERSION = 1
_KEPT_SENDERS = 8  # only the last one is running; the others are refused
KEPT_IDS = 32  # an earlier one is refused by its number or its time
_RE_SENDER = re.compile(r"[0-9a-f]{12}")
_RE_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_RETRY_S = 0.1  # another program may hold the file just now


class NewestSearch(NamedTuple):
    ticks: int = 0
    numbers: tuple[tuple[str, int], ...] = ()  # sender and its newest number, the running one last
    done: tuple[str, ...] = ()  # ids that were taken or given up, the latest last; not to be searched for again
    # The last heartbeat: of the searches of `told_by` up to number `told_upto` only `wanted` were not called off
    told_by: str = ""
    told_upto: int = 0
    wanted: tuple[str, ...] = ()


def order_path() -> Path:
    return local_folder() / "search-order.json"


def _spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="MammoSearchOrder").start()


def _read_told(told: Any) -> tuple[str, int, tuple[str, ...]]:
    """Nothing for a file of an earlier version, which has none. The rest of the file counts all the same."""
    if not isinstance(told, dict):
        return "", 0, ()
    sender, upto, wanted = told.get("sender"), told.get("upto"), told.get("wanted")
    if (
        isinstance(sender, str) and _RE_SENDER.fullmatch(sender) and type(upto) is int and isinstance(wanted, list)
        and all(isinstance(rid, str) and _RE_REQUEST_ID.fullmatch(rid) for rid in wanted)
    ):
        return sender, upto, tuple(wanted)
    return "", 0, ()


class SearchOrderStore:
    """save() never waits for the disk: searches arrive on the thread that reads the COM port."""

    def __init__(self, path: Path | None = None, spawn: Callable[[Callable[[], None]], None] = _spawn) -> None:
        self._path = path if path is not None else order_path()
        self._spawn = spawn
        self._lock = threading.Condition()
        self._next: NewestSearch | None = None  # not on the disk yet, or it could not be written
        self._writing = False
        self._error = ""  # why the last attempt failed

    def load(self) -> NewestSearch:
        """Nothing when the file is missing or damaged, which is what it was like without a file."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            ticks, numbers = data["ticks"], data["numbers"]
            if data["version"] != _VERSION or type(ticks) is not int or ticks < 0:
                return NewestSearch()
            for sender, number in numbers:
                if not _RE_SENDER.fullmatch(sender) or type(number) is not int or number < 0:
                    return NewestSearch()
            done = data.get("done", [])
            if not isinstance(done, list) or not all(map(_RE_REQUEST_ID.fullmatch, done)):
                return NewestSearch()
            return NewestSearch(
                ticks, tuple((sender, number) for sender, number in numbers), tuple(done), *_read_told(data.get("told"))
            )
        except (OSError, ValueError, KeyError, TypeError):
            return NewestSearch()

    def flush(self, timeout_s: float) -> bool:
        """Wait until what was handed to save() last is on the disk, and try again if it could not be written.
        False: it is not there, because of an error or because there was no time; see `problem`."""
        deadline = time.monotonic() + timeout_s
        while True:
            with self._lock:
                self._lock.wait_for(lambda: not self._writing, max(0.0, deadline - time.monotonic()))
                if self._writing:
                    return False
                if self._next is None:
                    return True
            if time.monotonic() >= deadline:
                return False
            self._start()
            with self._lock:
                self._lock.wait_for(lambda: not self._writing, max(0.0, deadline - time.monotonic()))
                failed = self._next is not None and not self._writing
            if failed:
                time.sleep(min(_RETRY_S, max(0.0, deadline - time.monotonic())))

    @property
    def problem(self) -> str:
        """"" when everything is on the disk, else the kind of error, or "timeout" while there was none."""
        with self._lock:
            return "" if self._next is None and not self._writing else self._error or "timeout"

    def log_unsaved(self) -> None:
        """After flush() was False: leave a line for diagnosis beside the file, if the disk lets us."""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        try:
            with self._path.with_name("search-order-errors.log").open("a", encoding="utf-8") as log:
                log.write(f"{now} search order not saved at exit: {self.problem or 'late'}\n")
        except OSError:
            pass

    def save(self, newest: NewestSearch) -> None:
        with self._lock:
            self._next = newest
        self._start()

    def _start(self) -> None:
        with self._lock:
            if self._writing:
                return
            self._writing = True
        try:
            self._spawn(self._write)
        except RuntimeError:  # no more threads; flush() tries again
            self._stopped("RuntimeError")

    def _stopped(self, error: str) -> None:
        with self._lock:
            self._error, self._writing = error, False
            self._lock.notify_all()

    def _write(self) -> None:
        while True:
            with self._lock:
                newest, self._next = self._next, None
                if newest is None:
                    self._stopped("")
                    return
            error = self._put(newest)
            with self._lock:
                if error and self._next is None:
                    self._next = newest  # tried again with the next save(), or by flush()
                    self._stopped(error)
                    return

    def _put(self, newest: NewestSearch) -> str:
        """"" once it is on the disk, else what went wrong."""
        # A cancel may name anything, but only what looks like an id is written down
        done = [rid for rid in newest.done if _RE_REQUEST_ID.fullmatch(rid)]
        data: dict[str, Any] = {
            "version": _VERSION, "ticks": newest.ticks, "numbers": newest.numbers[-_KEPT_SENDERS:],
            "done": done[-KEPT_IDS:],
        }
        if newest.told_by:
            data["told"] = {"sender": newest.told_by, "upto": newest.told_upto, "wanted": newest.wanted}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as out:
                out.write(json.dumps(data))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self._path)
        except OSError as exc:
            return type(exc).__name__
        return ""
