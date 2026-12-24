"""Let the suite run where the Windows-only or heavyweight packages are not installed.

Nothing here applies when the real package is available. Otherwise the module is replaced by a
stand-in, and a test that really needs the package is skipped with the reason instead of the
whole file failing to import.
"""

from __future__ import annotations

import importlib
import importlib.machinery
import os
import sys
import types
from pathlib import Path

import pytest

if sys.platform != "win32":  # also with a display: a test must not open windows on it
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "right-pc"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))


def _missing(name: str) -> bool:
    try:
        importlib.import_module(name)
    except ImportError:
        return True
    return False


def _install(name: str, module: types.ModuleType) -> None:
    module.__spec__ = importlib.machinery.ModuleSpec(name, None)
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)


class _SkipOnUse(types.ModuleType):
    """Any attribute is a class that can be subclassed; creating or calling one skips the test."""

    def __getattr__(self, name: str) -> object:
        if name.startswith("__"):
            raise AttributeError(name)
        package = self.__name__.split(".")[0]

        def refuse(*_args: object, **_kwargs: object) -> None:
            pytest.skip(f"{package} is not installed")

        if name.endswith("Error"):
            value = type(name, (Exception,), {})
        else:
            value = type(name, (), {"__init__": refuse})
        setattr(self, name, value)
        return value


if _missing("cv2"):
    _install("cv2", _SkipOnUse("cv2"))

if _missing("tkinter"):
    package = _SkipOnUse("tkinter")
    package.__path__ = []  # type: ignore[attr-defined]
    _install("tkinter", package)
    for child in ("ttk", "font", "filedialog", "messagebox"):
        _install(f"tkinter.{child}", _SkipOnUse(f"tkinter.{child}"))

if _missing("rapidocr_onnxruntime"):
    for name in ("rapidocr_onnxruntime", "rapidocr_onnxruntime.ch_ppocr_det", "rapidocr_onnxruntime.ch_ppocr_det.utils"):
        module = _SkipOnUse(name)
        module.__path__ = []  # type: ignore[attr-defined]
        _install(name, module)

if _missing("mss"):

    class _OneBlackMonitor:
        monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}] * 2

        def __enter__(self) -> _OneBlackMonitor:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def grab(self, area: dict[str, int]) -> object:
            width, height = area["width"], area["height"]
            data = bytes(4) * (width * height)
            return types.SimpleNamespace(width=width, height=height, size=(width, height), raw=data, bgra=data)

    fake = types.ModuleType("mss")
    fake.mss = _OneBlackMonitor  # type: ignore[attr-defined]
    _install("mss", fake)
