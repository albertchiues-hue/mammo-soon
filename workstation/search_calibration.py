"""Where SecurView's Patient List, Local Search dialog and image overlay are on this workstation.

The positions are measured once by the user (ui_search_calibrate.py) and kept in
%LOCALAPPDATA%\\MammoSoon\\auto-retrieval-calibration.json. A calibration made with
tools/LocalSearchTrial.ps1 is read as well when there is no calibration of our own; the
trial's file is never written. Neither file contains patient data: only rectangles,
program names, a colour and grey samples of the two buttons.

All rectangles are in physical pixels relative to the top left of the whole Windows desktop.
"""

from __future__ import annotations

import base64
import json
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

VERSION = 1


class Rect(NamedTuple):
    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def moved(self, dx: int, dy: int) -> Rect:
        return Rect(self.x + dx, self.y + dy, self.w, self.h)

    def contains(self, other: Rect) -> bool:
        return (
            self.x <= other.x and self.y <= other.y and other.right <= self.right and other.bottom <= self.bottom
        )

    def overlaps(self, other: Rect) -> bool:
        return self.x < other.right and other.x < self.right and self.y < other.bottom and other.y < self.bottom


@dataclass(frozen=True)
class Calibration:
    desktop: Rect
    # Patient List: the Local Search button, the rows (no header), and one selected row's cells
    list_program: str
    list_button: Rect
    list_button_stamp: bytes
    list_rows: Rect
    pid_cell: Rect
    accession_cell: Rect
    date_cell: Rect
    highlight: tuple[int, int, int]
    # Local Search dialog
    dialog_program: str = ""
    dialog_button: Rect | None = None
    dialog_button_stamp: bytes = b""
    dialog_input: Rect | None = None
    # The chart number and study date drawn on the images in the initial layout
    viewer_program: str = ""
    viewer_pid: Rect | None = None
    viewer_date: Rect | None = None

    @property
    def cells(self) -> tuple[Rect, Rect, Rect]:
        return self.pid_cell, self.accession_cell, self.date_cell

    @property
    def can_search(self) -> bool:
        return self.dialog_button is not None and self.dialog_input is not None

    @property
    def can_open(self) -> bool:
        return self.can_search and self.viewer_pid is not None and self.viewer_date is not None

    def physical(self, rect: Rect) -> Rect:
        return rect.moved(self.desktop.x, self.desktop.y)

    def missing(self) -> str:
        """The next calibration step still to be done, or "" when complete."""
        if not self.can_search:
            return "搜尋視窗"
        if not self.can_open:
            return "初始影像版面"
        return ""


_RECT_FIELDS = (
    "desktop", "list_button", "list_rows", "pid_cell", "accession_cell", "date_cell",
    "dialog_button", "dialog_input", "viewer_pid", "viewer_date",
)
_STAMP_FIELDS = ("list_button_stamp", "dialog_button_stamp")
_PROGRAM_FIELDS = ("list_program", "dialog_program", "viewer_program")


def local_folder() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return Path(base) / "MammoSoon"


def calibration_path() -> Path:
    return local_folder() / "auto-retrieval-calibration.json"


def trial_calibration_path() -> Path:
    return local_folder() / "LocalSearchTrial-v1.xml"


def to_json(cal: Calibration) -> str:
    data: dict[str, object] = {"version": VERSION, "highlight": list(cal.highlight)}
    for name in _RECT_FIELDS:
        rect = getattr(cal, name)
        data[name] = list(rect) if rect is not None else None
    for name in _STAMP_FIELDS:
        data[name] = base64.b64encode(getattr(cal, name)).decode("ascii")
    for name in _PROGRAM_FIELDS:
        data[name] = getattr(cal, name)
    return json.dumps(data, ensure_ascii=False, indent=2)


def from_json(text: str) -> Calibration:
    """Parse to_json() output; ValueError when it is anything else."""
    try:
        data = json.loads(text)
        if data["version"] != VERSION:
            raise ValueError("unknown calibration version")
        fields: dict[str, object] = {}
        for name in _RECT_FIELDS:
            raw = data[name]
            fields[name] = None if raw is None else _checked_rect(*raw)
        for name in _STAMP_FIELDS:
            fields[name] = base64.b64decode(data[name], validate=True)
        for name in _PROGRAM_FIELDS:
            fields[name] = str(data[name])
        red, green, blue = (int(v) for v in data["highlight"])
        cal = Calibration(highlight=(red, green, blue), **fields)  # type: ignore[arg-type]
        if any(getattr(cal, n) is None for n in _RECT_FIELDS[:6]):
            raise ValueError("incomplete calibration")
        return cal
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid calibration file") from exc


def _checked_rect(x: object, y: object, w: object, h: object) -> Rect:
    rect = Rect(int(x), int(y), int(w), int(h))  # type: ignore[call-overload]
    if rect.w <= 0 or rect.h <= 0:
        raise ValueError("empty rectangle in calibration")
    return rect


def from_trial_xml(text: str | bytes) -> Calibration:
    """Read LocalSearchTrial.ps1's XmlSerializer output (its LayoutData class)."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("invalid trial calibration") from exc

    def rect(node: ET.Element | None) -> Rect:
        if node is None:
            raise ValueError("incomplete trial calibration")
        return _checked_rect(*(node.findtext(k) or "" for k in ("X", "Y", "Width", "Height")))

    def rects(name: str, count: int) -> list[Rect] | None:
        nodes = root.findall(f"{name}/Rectangle")
        return [rect(n) for n in nodes] if len(nodes) == count else None

    listed = rects("List", 5)
    if listed is None:
        raise ValueError("incomplete trial calibration")
    argb = int(root.findtext("Highlight") or "") & 0xFFFFFF
    cal = Calibration(
        desktop=rect(root.find("Desktop")),
        list_program=root.findtext("ListProcess") or "",
        list_button=listed[0],
        list_button_stamp=base64.b64decode(root.findtext("LocalStamp") or ""),
        list_rows=listed[1],
        pid_cell=listed[2],
        accession_cell=listed[3],
        date_cell=listed[4],
        highlight=(argb >> 16, argb >> 8 & 0xFF, argb & 0xFF),
    )
    dialog = rects("Dialog", 2)
    if dialog is not None:
        cal = replace(
            cal,
            dialog_program=root.findtext("DialogProcess") or "",
            dialog_button=dialog[0],
            dialog_input=dialog[1],
            dialog_button_stamp=base64.b64decode(root.findtext("SearchStamp") or ""),
        )
    viewer = rects("Viewer", 2)
    if viewer is not None:
        cal = replace(
            cal,
            viewer_program=root.findtext("ViewerProcess") or "",
            viewer_pid=viewer[0],
            viewer_date=viewer[1],
        )
    return cal


def load_calibration() -> Calibration | None:
    """Our calibration, else the trial's, else None. An unreadable file counts as missing."""
    for path, parse in ((calibration_path(), from_json), (trial_calibration_path(), from_trial_xml)):
        try:
            return parse(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
    return None


def save_calibration(cal: Calibration) -> Path:
    path = calibration_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(to_json(cal), encoding="utf-8")
    os.replace(tmp, path)
    return path
