"""Preview window: the assistant checks which RIS orders go to the PACS batch.

Nothing is imported, queried or written to the review store until 確認匯入.
Cancelling leaves PACS, the review store and earlier progress untouched.
After 確認匯入 the window only hides until the PACS query really starts, so a
failed start or a cancelled final confirmation keeps the assistant's checks.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from . import prior_theme as theme
from . import worklist_preview as preview
from .prior_batch import Row

FONT = theme.FONT
COLS = ("勾選", "列號", "病歷號", "檢單號", "檢查日", "名稱", "檢查別", "醫令代碼", "命中／原因")
WIDTHS = (46, 52, 100, 140, 90, 190, 64, 84, 260)


class PreviewWindow:
    def __init__(self, master: tk.Misc, pv: preview.Preview, rules: preview.Rules, notice: str,
                 confirm: Callable[[list[Row]], None], cancel: Callable[[], None]):
        self.selection = preview.Selection(pv)
        self.confirm, self.cancel = confirm, cancel
        self.notice = notice
        self.rule_status = ""
        self.win = tk.Toplevel(master)
        self.win.title("Mammo Soon　｜　匯入預覽")
        self.win.minsize(980, 560)
        self.win.transient(master)
        self.view = tk.StringVar(value=preview.VIEWS[0])
        self.summary = tk.StringVar()
        self.notices = tk.StringVar()

        body = ttk.Frame(self.win, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        ttk.Label(body, text="匯入預覽：勾選要查詢舊片的檢單", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(body, textvariable=self.notices, foreground=theme.AMBER, wraplength=920,
                  justify="left").grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 6))
        bar = ttk.Frame(body)
        bar.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(bar, text="檢視").pack(side="left")
        box = ttk.Combobox(bar, textvariable=self.view, values=preview.VIEWS, width=8, state="readonly")
        box.pack(side="left", padx=8)
        box.bind("<<ComboboxSelected>>", lambda event: self.redraw())
        ttk.Label(bar, text="點一下或按空白鍵切換勾選。灰色列已排除或資料無效，不能勾選。",
                  style="Hint.TLabel").pack(side="left", padx=8)

        table = ttk.Frame(body)
        table.grid(row=3, column=0, sticky="nsew")
        self.tree = ttk.Treeview(table, columns=COLS, show="headings", selectmode="browse")
        for col, width in zip(COLS, WIDTHS):
            title = (pv.name_header or preview.ORDER_NAME) if col == "名稱" else col
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w" if col in ("名稱", "命中／原因") else "center",
                             stretch=col in ("名稱", "命中／原因"))
        self.tree.tag_configure("invalid", foreground="#8a8a8a")
        self.tree.tag_configure("conflict", **theme.WARN)
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom", fill="x")
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<ButtonRelease-1>", self.click)
        self.tree.bind("<space>", lambda event: self.toggle(self.tree.focus()))

        side = ttk.Frame(body, padding=(12, 0, 0, 0))
        side.grid(row=2, column=1, rowspan=2, sticky="ns")
        ttk.Label(side, text="名稱關鍵字（每行一個）").pack(anchor="w")
        self.keywords = tk.Text(side, width=22, height=8, font=(FONT, 10), **theme.TEXT)
        self.keywords.pack(anchor="w", pady=(2, 8))
        ttk.Label(side, text="醫令代碼（每行一個，完整相符）").pack(anchor="w")
        self.codes = tk.Text(side, width=22, height=5, font=(FONT, 10), **theme.TEXT)
        self.codes.pack(anchor="w", pady=(2, 8))
        self.keywords.insert("1.0", "\n".join(rules.keywords))
        self.codes.insert("1.0", "\n".join(rules.codes))
        ttk.Button(side, text="重新比對", command=self.rematch).pack(anchor="w")
        ttk.Label(side, text="規則存在本機。重新比對\n不會改掉手動勾選。", style="Hint.TLabel",
                  justify="left").pack(anchor="w", pady=6)

        bottom = ttk.Frame(body, padding=(8, 5))
        bottom.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(bottom, textvariable=self.summary, font=(FONT, 11, "bold")).pack(side="left")
        ttk.Button(bottom, text="取消", command=self.close).pack(side="right")
        self.confirm_btn = ttk.Button(bottom, text="確認匯入", command=self.ok, style="Primary.TButton")
        self.confirm_btn.pack(side="right", padx=8)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.redraw()

    def entry(self, iid: str) -> preview.Entry | None:
        for e in self.selection.preview.entries:
            if str(e.line) == iid:
                return e
        return None

    def click(self, event) -> None:
        if self.tree.identify_region(event.x, event.y) == "cell":
            self.toggle(self.tree.identify_row(event.y))

    def toggle(self, iid: str) -> None:
        e = self.entry(iid)
        if e is not None:
            self.selection.toggle(e)
            self.redraw()

    def redraw(self) -> None:
        focus = self.tree.focus()
        self.tree.delete(*self.tree.get_children())
        for e in self.selection.visible(self.view.get()):
            mark = "—" if not e.selectable else ("☑" if self.selection.checked(e) else "☐")
            pid, acc, exam = (e.row.pid, e.row.acc, e.row.exam) if e.row else ("", "", "")
            tags = ("invalid",) if not e.selectable else (("conflict",) if e.conflict else ())
            self.tree.insert("", "end", iid=str(e.line), tags=tags, values=(
                mark, e.line, pid, acc, exam, e.name, e.modality, e.code,
                e.error or e.excluded or e.conflict or e.hit))
        if focus and self.tree.exists(focus):
            self.tree.focus(focus)
            self.tree.selection_set(focus)
        n, people, rest = self.selection.counts()
        limit = (f"超過 {preview.MAX_PATIENTS} 位病人上限，請減少勾選或分批匯出。"
                 if people > preview.MAX_PATIENTS else "")
        self.summary.set(f"已選 {n} 張檢單、{people} 位病人；未選 {rest} 張。{limit}")
        self.confirm_btn.configure(state="normal" if n and not limit else "disabled")
        lines = [self.notice, *self.selection.preview.notices, self.rule_status]
        self.notices.set("\n".join(line for line in lines if line))

    def rematch(self) -> None:
        rules = preview.Rules(preview.parse_lines(self.keywords.get("1.0", "end")),
                              preview.parse_lines(self.codes.get("1.0", "end")))
        try:
            preview.save_rules(rules)
            self.rule_status = ""
        except OSError:
            self.rule_status = "規則無法儲存，本次仍套用。"
        self.notice = ""
        self.selection.rematch(rules)
        self.redraw()

    def ok(self) -> None:
        """Hide (not destroy) the preview: if PACS cannot start, show() brings the checks back."""
        rows = self.selection.chosen()
        if not rows or str(self.confirm_btn.cget("state")) == "disabled":
            return
        self.win.withdraw()
        self.confirm(rows)

    def show(self) -> None:
        self.win.deiconify()
        self.win.lift()

    def done(self) -> None:
        self.win.destroy()

    def close(self) -> None:
        self.win.destroy()
        self.cancel()
