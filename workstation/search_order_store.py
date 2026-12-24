"""Keeps the place of the newest search across a restart of the workstation program.

Without it a restarted program would take an older order that is still on the shared clipboard for new, or search
once more for the newest one. The file holds stamps, the random names of recent right-PC runs and the ids of the
latest searches that have had their turn, never a chart number or an accession.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Callable, NamedTuple

from workstation.search_calibration import local_folder

_VERSION = 1
_KEPT_SENDERS = 8  # only the last one is running; the others are refused
KEPT_IDS = 32  # an earlier one is refused by its number or its time
_RE_SENDER = re.compile(r"[0-9a-f]{12}")
_RE_REQUEST_ID = re.compile(r"[0-9a-f]{32}")


class NewestSearch(NamedTuple):
    ticks: int = 0
    numbers: tuple[tuple[str, int], ...] = ()  # sender and its newest number, the running one last
    done: tuple[str, ...] = ()  # ids that were taken or given up, the latest last; not to be searched for again


def order_path() -> Path:
    return local_folder() / "search-order.json"


def _spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="MammoSearchOrder").start()


class SearchOrderStore:
    """save() never waits for the disk: searches arrive on the thread that reads the COM port."""

    def __init__(self, path: Path | None = None, spawn: Callable[[Callable[[], None]], None] = _spawn) -> None:
        self._path = path if path is not None else order_path()
        self._spawn = spawn
        self._lock = threading.Condition()
        self._next: NewestSearch | None = None
        self._writing = False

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
            return NewestSearch(ticks, tuple((sender, number) for sender, number in numbers), tuple(done))
        except (OSError, ValueError, KeyError, TypeError):
            return NewestSearch()

    def flush(self, timeout_s: float) -> bool:
        """Wait until everything handed to save() has been written, or could not be; False: not in time."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._writing, timeout_s)

    def save(self, newest: NewestSearch) -> None:
        with self._lock:
            self._next = newest
            if self._writing:
                return
            self._writing = True
        self._spawn(self._write)

    def _write(self) -> None:
        while True:
            with self._lock:
                newest, self._next = self._next, None
                if newest is None:
                    self._writing = False
                    self._lock.notify_all()
                    return
            # A cancel may name anything, but only what looks like an id is written down
            done = [rid for rid in newest.done if _RE_REQUEST_ID.fullmatch(rid)]
            data = {
                "version": _VERSION, "ticks": newest.ticks, "numbers": newest.numbers[-_KEPT_SENDERS:],
                "done": done[-KEPT_IDS:],
            }
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self._path.with_suffix(".tmp")
                temporary.write_text(json.dumps(data), encoding="utf-8")
                os.replace(temporary, self._path)
            except OSError:
                pass  # the next one is tried again; until then it is as without a file
