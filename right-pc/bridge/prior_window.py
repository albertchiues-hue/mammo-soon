"""Standalone typist window. No bridge or RIS calls.

One screen: RIS worklist -> preview -> PACS -> local store -> typist review ->
NAS, plus the NAS folder setting and the physician's progress and monthly totals.
"""
from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

from . import prior_theme as theme
from . import prior_review_window as review_window
from .prior_progress import ProgressWindow
from . import prior_sync as sync


class PriorWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Mammo Soon　｜　舊片同步")
        root.minsize(1060, 720)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        theme.install(root)
        self.folder = None
        self.tasks = review_window.Busy(root)
        self.progress = None
        self.location = tk.StringVar(value="未設定同步資料夾")

        top = ttk.Frame(root, padding=(12, 7))
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="乳攝舊片", style="Title.TLabel").pack(side="left")
        ttk.Button(top, text="停用同步", command=self.disable).pack(side="right")
        ttk.Button(top, text="選擇資料夾…", command=self.choose).pack(side="right", padx=6)
        ttk.Button(top, text="進度與月統計", command=self.track).pack(side="right", padx=6)
        ttk.Label(top, textvariable=self.location, style="Hint.TLabel", wraplength=440).pack(
            side="left", padx=14)

        holder = ttk.Frame(root, style="Page.TFrame")
        holder.grid(row=1, column=0, sticky="nsew", padx=10, pady=7)
        self.review = review_window.ReviewWindow(holder, lambda: self.folder, self.tasks)
        root.protocol("WM_DELETE_WINDOW", self.close)
        try:
            folder = sync.configured_folder()
        except (ValueError, OSError):
            self.review.folder_failed = True
            self.review.status.set("無法讀取設定，請重選資料夾。")
        else:
            if folder:
                self.connect(folder, remember=False)

    @property
    def busy(self):
        return self.tasks.active

    def close(self):
        if self.busy or self.totals_busy():
            self.review.status.set("請等 PACS 查詢、NAS 存取或統計讀取完成再關閉。")
            return
        if self.review.discard():
            self.root.destroy()

    def totals_busy(self):
        return bool(self.progress and self.progress.win.winfo_exists() and self.progress.busy.active)

    def leave_folder(self):
        """Before the folder changes: no task running, edits discarded, and the
        totals window (which reads only the folder it was opened with) closed.
        Not while that window is still reading."""
        if self.totals_busy():
            self.review.status.set("請等進度與月統計讀取完成再更換資料夾。")
            return False
        if not self.review.discard():
            return False
        if self.progress and self.progress.win.winfo_exists():
            self.progress.close()
        self.progress = None
        return True

    def choose(self):
        path = filedialog.askdirectory(parent=self.root, mustexist=True, title="選擇院內專用共用資料夾")
        if path and self.leave_folder():
            self.connect(Path(path), remember=True)

    def connect(self, folder, remember):
        self.folder = None
        self.location.set("正在連線至共用資料夾…")

        def open_folder():
            sync.index(folder)
            if remember:
                sync.configure(folder)

        def ready(_):
            self.folder = folder
            self.review.folder_failed = False
            self.location.set(str(folder))
            self.review.reload(force=True)

        def failed(message):
            self.review.folder_failed = True
            self.location.set("無法連線，請重新選擇共用資料夾。")
            self.review.reload(force=True)
            self.review.status.set(message)

        self.review.status.set("正在存取共用資料夾…")
        self.tasks.run(open_folder, ready, failed, "無法讀取共用資料夾，請確認連線與權限。")

    def disable(self):
        if self.leave_folder():
            try:
                sync.configure(None)
            except OSError:
                self.review.status.set("無法儲存設定，停用失敗。")
                return
            self.folder = None
            self.review.folder_failed = False
            self.review.reload(force=True)
            self.location.set("未設定同步資料夾")
            self.review.status.set("本機已停用，共用檔案維持原樣。")

    # -------------------------------------------------------- physician totals

    def track(self):
        if not self.folder:
            self.review.status.set("請先選擇 NAS 共用資料夾。")
            return
        if self.progress and self.progress.win.winfo_exists():
            self.progress.win.lift()
            if self.progress.busy.active:
                return
            self.progress.folder = self.folder
            self.progress.reload()
            return
        self.progress = ProgressWindow(self.root, self.folder)


def main():
    """MammoSoon-Priors.exe and 舊片同步: the same window for typists and physicians."""
    root = tk.Tk()
    PriorWindow(root)
    root.mainloop()
