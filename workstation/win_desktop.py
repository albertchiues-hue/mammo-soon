"""The few Win32 calls the image search needs: look at the screen, press keys, click.

Everything that decides *whether* to act lives in local_search.py and only sees the Desktop
interface, so it can be tested against a simulated screen.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import wintypes
from typing import NamedTuple, Protocol

import numpy as np

from workstation.search_calibration import Rect

VK_TAB = 0x09
VK_G = 0x47
VK_HYPHEN = 0xBD
_VK_SHIFT = 0x10
_VK_CAPITAL = 0x14
_VK_ESCAPE = 0x1B
# Mouse buttons, Shift, Ctrl, Alt, Esc and both Windows keys
_HELD_KEYS = (0x01, 0x02, _VK_SHIFT, 0x11, 0x12, _VK_ESCAPE, 0x5B, 0x5C)


class Program(NamedTuple):
    name: str     # executable without ".exe"
    product: str  # ProductName from its version information


class Desktop(Protocol):
    """Screen, pointer and keyboard in physical desktop pixels. Window handles are plain ints."""

    def bounds(self) -> Rect: ...
    def grab(self, rect: Rect) -> np.ndarray: ...
    def foreground(self) -> int: ...
    def window_at(self, point: tuple[int, int]) -> int: ...
    def owner_of(self, window: int) -> int: ...
    def process_of(self, window: int) -> int: ...
    def program_of(self, window: int) -> Program: ...
    def input_held(self) -> bool: ...
    def escape_held(self) -> bool: ...
    def caps_lock(self) -> bool: ...
    def press(self, key: int, shift: bool = False) -> None: ...
    def move(self, point: tuple[int, int]) -> bool: ...
    def cursor(self) -> tuple[int, int]: ...
    def click(self) -> None: ...
    def double_click_s(self) -> float: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def release(self) -> None: ...


class WindowsDesktop:
    """Desktop on the real Windows session. The process must be per-monitor DPI aware."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("WindowsDesktop requires Windows")
        self._user = u = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel = k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._version = v = ctypes.WinDLL("version", use_last_error=True)
        self._grabbers = threading.local()

        u.GetForegroundWindow.restype = wintypes.HWND
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.WindowFromPoint.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.GetKeyState.argtypes = [ctypes.c_int]
        u.GetKeyState.restype = ctypes.c_short
        u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u.SetCursorPos.restype = wintypes.BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u.mouse_event.argtypes = [wintypes.DWORD] * 4 + [ctypes.c_size_t]
        u.mouse_event.restype = None
        u.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
        u.keybd_event.restype = None

        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        v.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        v.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        v.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        v.GetFileVersionInfoW.restype = wintypes.BOOL
        v.VerQueryValueW.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)
        ]
        v.VerQueryValueW.restype = wintypes.BOOL
        self._products: dict[str, str] = {}

    # --- looking ---
    def bounds(self) -> Rect:
        return Rect(*(int(self._user.GetSystemMetrics(i)) for i in (76, 77, 78, 79)))  # SM_*VIRTUALSCREEN

    def grab(self, rect: Rect) -> np.ndarray:
        # An mss instance belongs to the thread that made it; making one costs more than a grab
        grabber = getattr(self._grabbers, "mss", None)
        if grabber is None:
            import mss

            grabber = self._grabbers.mss = mss.mss()
        shot = grabber.grab({"left": rect.x, "top": rect.y, "width": rect.w, "height": rect.h})
        bgra = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)
        return bgra[:, :, 2::-1].copy()

    def release(self) -> None:
        """Free the calling thread's screen grabber. Windows does not do so when the thread ends."""
        grabber = getattr(self._grabbers, "mss", None)
        if grabber is not None:
            del self._grabbers.mss
            grabber.close()

    def foreground(self) -> int:
        return int(self._user.GetForegroundWindow() or 0)

    def window_at(self, point: tuple[int, int]) -> int:
        window = self._user.WindowFromPoint(wintypes.POINT(*point))
        return int(self._user.GetAncestor(window, 2) or 0) if window else 0  # GA_ROOT

    def owner_of(self, window: int) -> int:
        return int(self._user.GetAncestor(window, 3) or 0) if window else 0  # GA_ROOTOWNER

    def process_of(self, window: int) -> int:
        pid = wintypes.DWORD(0)
        if window:
            self._user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        return int(pid.value)

    def program_of(self, window: int) -> Program:
        path = self._image_path(self.process_of(window))
        if not path:
            return Program("", "")
        if path not in self._products:
            self._products[path] = self._product_name(path)
        return Program(os.path.splitext(os.path.basename(path))[0], self._products[path])

    def _image_path(self, pid: int) -> str:
        handle = self._kernel.OpenProcess(0x1000, False, pid) if pid else None  # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            ok = self._kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            return buf.value if ok else ""
        finally:
            self._kernel.CloseHandle(handle)

    def _product_name(self, path: str) -> str:
        size = self._version.GetFileVersionInfoSizeW(path, None)
        data = ctypes.create_string_buffer(size) if size else None
        if data is None or not self._version.GetFileVersionInfoW(path, 0, size, data):
            return ""
        value, length = ctypes.c_void_p(), wintypes.UINT(0)

        def query(block: str) -> bool:
            found = self._version.VerQueryValueW(data, block, ctypes.byref(value), ctypes.byref(length))
            return bool(found and value.value and length.value)

        languages = ["040904b0", "040904e4", "000004b0"]
        if query("\\VarFileInfo\\Translation"):
            words = ctypes.cast(value, ctypes.POINTER(wintypes.WORD))
            languages.insert(0, f"{words[0]:04x}{words[1]:04x}")
        for language in languages:
            if query(f"\\StringFileInfo\\{language}\\ProductName"):
                return ctypes.wstring_at(value.value).strip()
        return ""

    # --- the user's own input ---
    def _down(self, key: int) -> bool:
        return self._user.GetAsyncKeyState(key) < 0

    def input_held(self) -> bool:
        return any(self._down(key) for key in _HELD_KEYS)

    def escape_held(self) -> bool:
        return self._down(_VK_ESCAPE)

    def caps_lock(self) -> bool:
        return bool(self._user.GetKeyState(_VK_CAPITAL) & 1)

    # --- acting ---
    def press(self, key: int, shift: bool = False) -> None:
        if shift:
            self._user.keybd_event(_VK_SHIFT, 0, 0, 0)
        try:
            self._user.keybd_event(key, 0, 0, 0)
            self._user.keybd_event(key, 0, 2, 0)
        finally:
            if shift:
                self._user.keybd_event(_VK_SHIFT, 0, 2, 0)

    def move(self, point: tuple[int, int]) -> bool:
        return bool(self._user.SetCursorPos(*point))

    def cursor(self) -> tuple[int, int]:
        pt = wintypes.POINT()
        self._user.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def click(self) -> None:
        self._user.mouse_event(0x0002, 0, 0, 0, 0)
        self._user.mouse_event(0x0004, 0, 0, 0, 0)

    def double_click_s(self) -> float:
        return int(self._user.GetDoubleClickTime()) / 1000.0

    # --- time ---
    def now(self) -> float:
        return time.perf_counter()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
