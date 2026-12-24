"""Read-only NAS totals and the local review list's progress. No PACS calls.

Overall completion is read in RIS (temp-saved reports), so there is no Excel
comparison here.
"""
from __future__ import annotations

from datetime import date
import tkinter as tk
from tkinter import ttk

from . import handoff_store as store
from . import prior_theme as theme
from . import prior_review as review
from . import prior_sync as sync
from .prior_review_window import DAY_MOVED, NAS_ERROR, Busy, FONT


def monthly(snapshots):
    totals = {}
    for snap in snapshots.values():
        done = snap.completion
        if done:
            counts = totals.setdefault(done.at[:7], dict.fromkeys(sync.ASSISTANTS, 0))
            counts[done.assistant] += 1
    return totals


def one_per_order(folder, snapshots):
    """The results that count for the totals: an order with one under both of its accessions counts
    once, by its first completion."""
    known = store.listing(folder)
    totals = dict(snapshots)
    for key in known.links:
        old = snapshots.get(key)
        try:
            new = snapshots.get(store.linked_key(folder, key))
        except (OSError, ValueError):
            continue
        if new is not None and new.completion and old is not None and old.completion:
            later = key if old.completion.at >= new.completion.at else new.case.key
            totals.pop(later, None)
    return totals


def match_rows(rows, snapshots, errors, moved=()):
    """`errors` and `moved` as the review list has them, see prior_review.check. An order under its
    PACS accession shows what the order has."""
    for row in rows:
        case = sync.Case.identify(row.pid, row.acc, row.exam)
        snap = snapshots.get(case.key)
        done = None
        if case.key in moved or (snap and snap.case != case):
            state = DAY_MOVED
        elif case.key in errors:
            state = NAS_ERROR
        elif snap and snap.completion:
            state, done = "已完成", snap.completion
        elif snap:
            state = "未署名"
        else:
            state = "待處理"
        yield (case.exam, row.pid, row.acc, state, done.assistant if done else "",
               done.at.replace("T", " ") if done else "")


class ProgressWindow:
    COLS = ("檢查日", "病歷號", "檢查單號", "狀態", "打字員", "首次完成時間")

    def __init__(self, master, folder):
        self.folder = folder
        self.win = tk.Toplevel(master)
        self.win.title("Mammo Soon　｜　打字員進度與月統計")
        self.busy = Busy(self.win)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.month = tk.StringVar(value=date.today().isoformat()[:7])
        self.summary = tk.StringVar()
        self.source = tk.StringVar(value="本機審核名單")
        self.status = tk.StringVar()
        self.view = tk.StringVar(value="全部")
        self.warning = tk.StringVar()
        self.totals = {}
        self.rows = []
        self.column, self.descending = 0, False
        body = ttk.Frame(self.win, padding=16)
        body.pack(fill="both", expand=True)
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        ttk.Label(bar, text="NAS 月統計", style="Title.TLabel").pack(side="left")
        self.months = ttk.Combobox(bar, textvariable=self.month, width=10, state="readonly")
        self.months.pack(side="left", padx=14)
        self.months.bind("<<ComboboxSelected>>", self.count)
        ttk.Label(bar, textvariable=self.summary, foreground=theme.GREEN,
                  font=(FONT, 12, "bold")).pack(side="left")
        ttk.Button(bar, text="重新整理", command=self.reload).pack(side="right")
        ttk.Label(body, text="按首次完成月份計算，每張檢查單只計一次。月統計涵蓋整個 NAS 資料夾，不受下方篩選影響。",
                  style="Hint.TLabel").pack(anchor="w", pady=6)
        ttk.Label(body, textvariable=self.warning, foreground=theme.AMBER).pack(anchor="w")
        ttk.Separator(body).pack(fill="x", pady=10)
        bar = ttk.Frame(body)
        bar.pack(fill="x", pady=(0, 10))
        ttk.Label(bar, textvariable=self.source, font=(FONT, 12, "bold")).pack(side="left")
        box = ttk.Combobox(bar, textvariable=self.view, width=10, state="readonly",
                           values=("全部", "待處理", "已完成", "未署名", DAY_MOVED, NAS_ERROR, *sync.ASSISTANTS))
        box.pack(side="left", padx=12)
        box.bind("<<ComboboxSelected>>", self.render)
        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=self.COLS, show="headings", height=15)
        for i, (c, w) in enumerate(zip(self.COLS, (110, 110, 175, 90, 100, 175))):
            self.tree.heading(c, text=c, command=lambda i=i: self.sort(i))
            self.tree.column(c, width=w, anchor="center")
        self.tree.tag_configure("已完成", **theme.DONE)
        for state in (DAY_MOVED, NAS_ERROR):
            self.tree.tag_configure(state, **theme.WARN)
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        ttk.Label(body, textvariable=self.status, foreground=theme.DEEP).pack(anchor="w", pady=8)
        ttk.Label(body, text="未署名代表 NAS 有資料，但沒有打字員完成紀錄。").pack(anchor="w")
        self.reload()

    def close(self):
        if not self.busy.active:
            self.win.destroy()

    def reload(self):
        if self.busy.active:
            return
        self.rows, self.totals = [], {}
        self.tree.delete(*self.tree.get_children())
        self.summary.set("")
        self.warning.set("")
        self.status.set("正在讀取 NAS…")

        def load():
            records = review.load_all()
            snapshots, errors = sync.scan(self.folder)
            return (monthly(one_per_order(self.folder, snapshots)),
                    list(match_rows(records, *review.check(self.folder, records))), len(errors))

        def show(data):
            self.totals, self.rows, invalid = data
            if invalid:
                self.warning.set(f"有 {invalid} 筆最新檔無法讀取，統計可能不完整。")
            self.months.configure(values=sorted({date.today().isoformat()[:7], *self.totals}, reverse=True))
            self.count()
            self.render()

        self.busy.run(load, show, self.status.set, failure="讀取失敗，請確認 NAS 連線、權限與名單檔案。")

    def count(self, event=None):
        counts = self.totals.get(self.month.get(), {})
        self.summary.set("　　 ".join(f"{name}  {counts.get(name, 0)} 份" for name in sync.ASSISTANTS))

    def sort(self, i):
        self.descending = self.column == i and not self.descending
        self.column = i
        self.render()

    def render(self, event=None):
        self.tree.delete(*self.tree.get_children())
        completed = sum(row[3] == "已完成" for row in self.rows)
        moved = sum(row[3] == DAY_MOVED for row in self.rows)
        for row in sorted(self.rows, key=lambda r: r[self.column], reverse=self.descending):
            if self.view.get() in ("全部", row[3], row[4]) or (self.view.get() == "待處理" and row[3] == "未署名"):
                self.tree.insert("", "end", values=row, tags=(row[3],))
        self.status.set(f"名單共 {len(self.rows)} 筆　已完成 {completed} 筆　目前顯示 {len(self.tree.get_children())} 筆"
                        + (f"　{DAY_MOVED} {moved} 筆（資料異常），請人工檢查" if moved else "")
                        if self.rows else "本機沒有名單。整體完成進度請看 RIS 暫存狀態。")
