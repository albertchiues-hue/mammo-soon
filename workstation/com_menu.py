"""Tray submenu with the state of the COM connection to the right PC."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu

from workstation import __version__
from workstation.link_health import skew_reminder, write_diagnostics
from workstation.search_calibration import local_folder
from workstation.serial_link import WorkstationComLink


def describe_right_pc(link: WorkstationComLink, used: bool) -> str:
    if not used:
        return "右機：未使用序列線（設定為僅使用剪貼簿）"
    peer = link.peer
    if peer is None:
        return "右機：序列線未連線"
    return f"右機：已連線 {link.port}（{'舊版程式' if peer.old else 'v' + peer.version}）"


class ComMenu(QObject):
    def __init__(
        self,
        link: WorkstationComLink,
        used: Callable[[], bool],
        notify: Callable[[str, bool], None],
        *,
        folder: Callable[[], Path] = local_folder,
        parent: QObject | None = None,
    ) -> None:
        """`used`: may the COM port be used, or only the clipboard?"""
        super().__init__(parent)
        self._link = link
        self._used = used
        self._notify = notify
        self._folder = folder
        self._told_of_clocks = False
        self.menu = QMenu("左右機連線")
        self._act_peer = QAction("", self.menu)
        self._act_quality = QAction("", self.menu)
        for action in (self._act_peer, self._act_quality):
            action.setEnabled(False)
            self.menu.addAction(action)
        self.menu.addSeparator()
        act_export = QAction("匯出連線診斷檔（不含病人資料）", self.menu)
        act_export.triggered.connect(self.export)
        self.menu.addAction(act_export)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(1000)
        self.refresh()

    def stop(self) -> None:
        self._timer.stop()

    def refresh(self) -> None:
        self._act_peer.setText(describe_right_pc(self._link, self._used()))
        self._act_quality.setText(self._link.stats.summary())
        reminder = skew_reminder(self._link.stats.skew_s)
        if reminder and not self._told_of_clocks:  # once in every run of the program
            self._told_of_clocks = True
            self._notify(reminder, True)

    def export(self) -> Path | None:
        peer = self._link.peer
        try:
            path = write_diagnostics(
                self._folder(), "left", __version__, {self._link.port or "none": self._link.stats.snapshot()},
                connected=peer is not None, otherVersion=peer.version if peer is not None else "",
            )
        except OSError as exc:
            self._notify(f"無法寫入診斷檔（{type(exc).__name__}）。", True)
            return None
        self._notify(f"診斷檔已存到 {path}", False)
        return path
