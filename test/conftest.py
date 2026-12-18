"""Shared test setup.

Windows is the only production platform. On other systems (CI or a Linux
development box) the Win32 clipboard module cannot load, so a stand-in with
the same two functions is installed before any test imports it. Nothing here
runs on Windows.
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "right-pc"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

if sys.platform != "win32":
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    if "workstation.clipboard_win" not in sys.modules:
        stub = types.ModuleType("workstation.clipboard_win")
        stub._text = ""

        def get_clipboard_text() -> str:
            return stub._text

        def set_clipboard_text(text: str) -> None:
            stub._text = text

        stub.get_clipboard_text = get_clipboard_text
        stub.set_clipboard_text = set_clipboard_text
        sys.modules["workstation.clipboard_win"] = stub
