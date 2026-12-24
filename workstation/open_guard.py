"""A small file that survives a restart: "somebody has to look at SecurView before we go on".

It is written before a search touches SecurView and removed when the search ended in a known, safe
state. After an unsafe stop, a crash or a power cut it is therefore still there, also when the
settings could not be saved, and receiving does not start again by itself. It holds no patient data.

Two things keep it there, and one never removes it for the other: a search that is not over yet, and
an end that somebody has to look at first.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Callable

from workstation.search_calibration import calibration_path

_TEXT = b"Automatic image retrieval was not finished safely. Check SecurView, then switch it on again.\n"


def guard_path() -> Path:
    return calibration_path().with_name("auto-retrieval-unverified.txt")


class OpenGuard:
    """Used by the GUI thread and the searching thread."""

    def __init__(self, path: Callable[[], Path] = guard_path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._held = False  # by hold(): the end of a search must not remove it
        self._searching = False  # from arm() to the end of that search: release() must not remove it

    def beside(self, name: str) -> OpenGuard:
        """Another one of its own, in the same folder."""
        return OpenGuard(lambda: self._path().with_name(name))

    @property
    def armed(self) -> bool:
        """Also true when nobody can tell."""
        try:
            self._path().stat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

    def arm(self) -> bool:
        """Before a search. False: it is not on the disk, so nothing may be opened."""
        with self._lock:
            self._searching = self._write()
            return self._searching

    def disarm(self) -> None:
        """After a search that ended safely."""
        with self._lock:
            self._searching = False
            if not self._held:
                self._remove()

    def keep(self) -> None:
        """After a search that did not: the file stays until release()."""
        with self._lock:
            self._searching = False

    def hold(self) -> bool:
        """Stay off after a restart until release(), whatever a search still running does."""
        with self._lock:
            self._held = True
            return self._write()

    def release(self) -> None:
        """The user switched receiving on, having looked at SecurView. An earlier search may still be
        checking the images it opened; its record is only lifted by its own end."""
        with self._lock:
            self._held = False
            if not self._searching:
                self._remove()

    def _write(self) -> bool:
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as out:
                out.write(_TEXT)
                out.flush()
                os.fsync(out.fileno())
            return path.read_bytes() == _TEXT
        except OSError:
            return False

    def _remove(self) -> None:
        try:
            self._path().unlink(missing_ok=True)
        except OSError:
            pass  # left behind it only asks for one more look at the next start
