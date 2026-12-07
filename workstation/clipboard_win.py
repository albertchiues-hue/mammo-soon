"""Atomic Win32 Unicode clipboard read/write with retries for Wormhole Switch."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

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

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _open_clipboard_with_retry(retries: int = 8, delay_sec: float = 0.025) -> None:
    for attempt in range(retries):
        if user32.OpenClipboard(None):
            return
        if attempt < retries - 1:
            time.sleep(delay_sec)
    err = ctypes.get_last_error()
    raise OSError(f"Failed to open Windows clipboard (WinError {err})")


def set_clipboard_text(text: str) -> None:
    """Write UTF-16LE text to the Windows clipboard safely."""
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

    _open_clipboard_with_retry()
    try:
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(h_mem)
            raise OSError("EmptyClipboard failed")
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            raise OSError("SetClipboardData failed")
        # Ownership transferred to the OS once SetClipboardData succeeds
        h_mem = None
    finally:
        user32.CloseClipboard()


def get_clipboard_text() -> str:
    """Read UTF-16LE text from the Windows clipboard, returning '' if unavailable."""
    _open_clipboard_with_retry()
    try:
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
    finally:
        user32.CloseClipboard()
