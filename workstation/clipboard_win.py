"""Atomic Win32 Unicode clipboard read/write with retries for Wormhole Switch.

Importable anywhere; off Windows every call raises OSError and the sequence number is 0.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from typing import Callable

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

user32 = kernel32 = None
if sys.platform == "win32":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL


class ClipboardChanged(OSError):
    """Something else was copied: the clipboard does not hold what the caller expects."""


class ClipboardOverwritten(ClipboardChanged):
    """Our text was on the clipboard, if only for a moment: somebody may have read it."""


class ClipboardCancelled(OSError):
    """The caller changed its mind while waiting for the clipboard; nothing was written."""


def _open_clipboard_with_retry(retries: int = 8, delay_sec: float = 0.025) -> None:
    if user32 is None:
        raise OSError("The Windows clipboard is not available on this system")
    for attempt in range(retries):
        if user32.OpenClipboard(None):
            return
        if attempt < retries - 1:
            time.sleep(delay_sec)
    err = ctypes.get_last_error()
    raise OSError(f"Failed to open Windows clipboard (WinError {err})")


def _global_text(text: str) -> int:
    encoded = (text + "\0").encode("utf-16-le")
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not h_mem:
        raise MemoryError("GlobalAlloc failed for clipboard text")
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        raise MemoryError("GlobalLock failed for clipboard text")
    try:
        ctypes.memmove(ptr, encoded, len(encoded))
    finally:
        kernel32.GlobalUnlock(h_mem)
    return h_mem


def _write_text(text: str, expected_seq: int | None, cancelled: Callable[[], bool] = lambda: False) -> int:
    """Returns the sequence number read before anybody else could write."""
    _open_clipboard_with_retry()
    try:
        if cancelled():  # asked here because opening may have taken a while
            raise ClipboardCancelled("Not wanted any more")
        # Nobody else can change the clipboard while it is open, so this check cannot race.
        if expected_seq is not None and clipboard_sequence() != expected_seq:
            raise ClipboardChanged("The clipboard changed before it could be written")
        h_mem = _global_text(text)
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(h_mem)
            raise OSError("EmptyClipboard failed")
        # Ownership passes to the OS once SetClipboardData succeeds
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            raise OSError("SetClipboardData failed")
        return clipboard_sequence()
    finally:
        user32.CloseClipboard()


def clipboard_sequence() -> int:
    """Number that changes with every clipboard change; 0 when it cannot be read."""
    return int(user32.GetClipboardSequenceNumber()) if user32 is not None else 0


def set_clipboard_text(text: str) -> None:
    """Write UTF-16LE text to the Windows clipboard safely."""
    _write_text(text, None)


def replace_clipboard_text(text: str, expected_seq: int, cancelled: Callable[[], bool] = lambda: False) -> int:
    """Write only if the clipboard is still at `expected_seq`, and not once `cancelled()`; return the
    sequence number of our text.

    Closing the clipboard may still raise the number, so it is read once more, together with the
    text: the number of something copied right after ours must never pass for ours.
    """
    written = _write_text(text, expected_seq, cancelled)
    try:
        _open_clipboard_with_retry()
    except OSError:
        return written  # at worst our own text is later taken for somebody else's
    try:
        try:
            ours = _open_text() == text
        except OSError:
            ours = False  # the text has been there all the same: not to be mistaken for "never written"
        if not ours:
            raise ClipboardOverwritten("Something else was copied right after writing")
        return clipboard_sequence()
    finally:
        user32.CloseClipboard()


def clear_clipboard_if(text: str, expected_seq: int) -> int:
    """Empty the clipboard only if it still holds exactly the `text` written at `expected_seq`.

    Returns the sequence number of the empty clipboard, read before anybody else could write, or 0
    when it holds something else and was left alone. Raises OSError while it cannot be emptied."""
    if clipboard_sequence() != expected_seq or get_clipboard_text() != text:
        return 0
    _open_clipboard_with_retry()
    try:
        if clipboard_sequence() != expected_seq:
            return 0
        if not user32.EmptyClipboard():
            raise OSError("EmptyClipboard failed")
        return clipboard_sequence()
    finally:
        user32.CloseClipboard()


def get_clipboard_text() -> str:
    """Read UTF-16LE text from the Windows clipboard, returning '' if unavailable."""
    _open_clipboard_with_retry()
    try:
        return _open_text()
    finally:
        user32.CloseClipboard()


def _open_text() -> str:
    """The text on the clipboard, which this process has open."""
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    if not handle:
        return ""
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        return ""
    try:
        return ctypes.wstring_at(ptr)
    finally:
        kernel32.GlobalUnlock(handle)
