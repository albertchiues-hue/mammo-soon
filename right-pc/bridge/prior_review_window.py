"""Import and review windows for batch prior lookups (assistant PC).

ImportWindow: RIS worklist XLS -> G3PACS (PacsBatch.exe) -> local review store.
ReviewWindow: the assistant checks each case (Impression text, BI-RADS, source),
edits if needed, then publishes it to the shared folder. Nothing reaches the
shared folder from the import step.
"""
from __future__ import annotations

from pathlib import Path
from copy import deepcopy
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import prior_batch as batch
from . import prior_review as review
from . import prior_sync as sync

FONT = "Microsoft JhengHei UI"


class Busy:
    """Run `fn` off the Tk thread; call `done(value)` or `fail(message)` on it."""

    def __init__(self, win: tk.Misc):
        self.win = win
        self.active = False

    def run(self, fn, done, fail, failure="操作失敗。"):
        self.active = True
        self.win.attributes("-disabled", True)
        q: Queue = Queue()

        def worker():
            try:
                q.put((True, fn()))
            except ValueError as e:
                q.put((False, str(e)))
            except Exception:
                q.put((False, failure))

        def poll():
            try:
                ok, value = q.get_nowait()
            except Empty:
                self.win.after(100, poll)
                return
            self.active = False
            self.win.attributes("-disabled", False)
            (done if ok else fail)(value)

        threading.Thread(target=worker, daemon=True).start()
        self.win.after(100, poll)


class ImportWindow:
    def __init__(self, master: tk.Misc, open_review):
        self.win = tk.Toplevel(master)
        self.win.title("Mammo Soon　｜　匯入名單查舊片")
        self.win.minsize(560, 260)
        self.open_review = open_review
        self.busy = Busy(self.win)
        self.status = tk.StringVar(value="1. G3PACS 停在查詢畫面，選好「病例號」及「儀器」兩個查詢欄位。\n"
                                         "2. 選 RIS 匯出的待報告名單（.xls）。\n"
                                         "結果只存在本機，需在審核視窗確認後才會同步到共用資料夾。")
        body = ttk.Frame(self.win, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="匯入名單查舊片", font=(FONT, 15, "bold")).pack(anchor="w")
        ttk.Label(body, textvariable=self.status, wraplength=520, justify="left").pack(anchor="w", pady=12)
        bar = ttk.Frame(body)
        bar.pack(fill="x", side="bottom")
        self.start_btn = ttk.Button(bar, text="選擇名單並開始…", command=self.start)
        self.start_btn.pack(side="left")
        ttk.Button(bar, text="開啟審核視窗", command=self.open_review).pack(side="right")
        self.win.protocol("WM_DELETE_WINDOW", self.close)

    def close(self):
        if self.busy.active:
            messagebox.showinfo("查詢中", "PACS 查詢進行中，請等完成。", parent=self.win)
            return
        self.win.destroy()

    def fail(self, message):
        self.start_btn.configure(state="normal")
        self.status.set(message)

    def start(self):
        if self.busy.active:
            return
        path = filedialog.askopenfilename(parent=self.win, title="選取 RIS 匯出的待報告名單",
                                          filetypes=[("Excel 97–2003", "*.xls")])
        if not path:
            return
        self.start_btn.configure(state="disabled")
        self.status.set("正在讀取名單並核對 PACS 畫面…")

        def prepare():
            rows = batch.worklist(Path(path))
            people = batch.patients(rows)
            return rows, people, batch.start(people)

        self.busy.run(prepare, self.ready, self.fail,
                      failure="無法啟動 PACS 查詢。請確認名單與 G3PACS 查詢畫面。")

    def ready(self, value):
        rows, people, proc = value
        if not messagebox.askokcancel("確認查詢 PACS 舊片", (
                f"名單 {len(rows)} 筆，共 {len(people)} 位病人。\n\n"
                "將依名單順序在 G3PACS 以病例號＋儀器 MG 查詢每位病人（其他查詢條件會清空），"
                "找出早於本次檢查日的乳攝，讀取報告的 Impression 並預填 BI-RADS。"
                "完成後 PACS 停在最後一位病人。\n\n期間請勿操作 PACS。\n"
                "結果只存在本機，待審核後才發布。\n\n開始？"),
                default="cancel", parent=self.win):
            batch.cancel(proc)
            self.fail("已取消，PACS 未動作。")
            return
        progress: Queue = Queue()
        self.status.set("正在查詢 PACS 舊片…")

        def go():
            run = batch.execute(proc, people, progress.put)
            counts = review.save_batch(rows, people, run.outcomes, batch.why)
            return run, counts

        def poll_progress():
            try:
                while True:
                    self.status.set(progress.get_nowait())
            except Empty:
                pass
            if self.busy.active:
                self.win.after(200, poll_progress)

        self.busy.run(go, self.finished, self.fail,
                      failure="查詢中斷，本機只保存了已完成的部分。請到審核視窗核對。")
        poll_progress()

    def finished(self, value):
        run, counts = value
        lines = [f"已存到本機待審核：有舊片 {counts['found']}、查無舊片 {counts['none']}、"
                 f"查詢失敗 {counts['failed']}（以名單筆數計）。"]
        for label, n in batch.reasons(run.outcomes).items():
            lines.append(f"　查詢失敗 {n} 位：{label}")
        if counts["errors"]:
            lines.append(f"{counts['errors']} 筆無法儲存，請核對。")
        if run.stop:
            lines.append(f"批次提前停止：{run.stop}")
        lines.append("請到審核視窗逐筆核對後發布。")
        text = "\n".join(lines)
        self.status.set(text)
        self.start_btn.configure(state="normal")
        (messagebox.showwarning if run.stop else messagebox.showinfo)("查詢完成", text, parent=self.win)
        self.open_review()


class ReviewWindow:
    COLS = ("本次檢查日", "病歷號", "檢查單號", "結果", "狀態")
    PCOLS = ("舊片攝影日", "來源", "報告狀態", "BI-RADS", "自動判讀")

    def __init__(self, master: tk.Misc, shared_folder):
        self.win = tk.Toplevel(master)
        self.win.title("Mammo Soon　｜　舊片審核")
        self.win.minsize(980, 600)
        self.shared_folder = shared_folder      # callable -> Path | None
        self.busy = Busy(self.win)
        self.records: list[review.Record] = []
        self.current: review.Record | None = None
        self.dirty = False
        self.status = tk.StringVar()
        self.header = tk.StringVar()
        self.state = tk.StringVar()
        self.source = tk.StringVar()
        self.report = tk.StringVar()
        self.grade = tk.StringVar()

        body = ttk.Frame(self.win, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(1, weight=1)
        ttk.Label(body, text="舊片審核", font=(FONT, 15, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Button(body, text="重新整理", command=self.reload).grid(row=0, column=1, sticky="e")

        left = ttk.Frame(body)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        left.rowconfigure(0, weight=1)
        self.cases = ttk.Treeview(left, columns=self.COLS, show="headings", selectmode="browse", height=20)
        for c, w in zip(self.COLS, (90, 85, 130, 80, 60)):
            self.cases.heading(c, text=c)
            self.cases.column(c, width=w, anchor="center")
        self.cases.tag_configure("published", foreground="#8a8a8a")
        self.cases.grid(row=0, column=0, sticky="nsew")
        sc = ttk.Scrollbar(left, command=self.cases.yview)
        sc.grid(row=0, column=1, sticky="ns")
        self.cases.configure(yscrollcommand=sc.set)
        self.cases.bind("<<TreeviewSelect>>", self.pick)

        right = ttk.Frame(body)
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(4, weight=1)
        ttk.Label(right, textvariable=self.header, font=(FONT, 11, "bold")).grid(row=0, column=0, sticky="w")
        bar = ttk.Frame(right)
        bar.grid(row=1, column=0, sticky="ew", pady=6)
        ttk.Label(bar, text="查詢結果").pack(side="left")
        self.state_box = ttk.Combobox(bar, textvariable=self.state, state="readonly", width=14,
                                      values=list(sync.STATES.values()))
        self.state_box.pack(side="left", padx=6)
        self.state_box.bind("<<ComboboxSelected>>", self.change_state)
        self.priors = ttk.Treeview(right, columns=self.PCOLS, show="headings", selectmode="browse", height=6)
        for c in self.PCOLS:
            self.priors.heading(c, text=c)
            self.priors.column(c, width=110, anchor="center")
        self.priors.grid(row=2, column=0, sticky="ew")
        self.priors.bind("<<TreeviewSelect>>", self.pick_prior)

        edit = ttk.Frame(right)
        edit.grid(row=3, column=0, sticky="ew", pady=6)
        self.editors = []
        for i, (label, var, values) in enumerate([
                ("來源", self.source, list(sync.SOURCES.values())),
                ("報告狀態", self.report, list(sync.REPORTS.values())),
                ("BI-RADS", self.grade, list(sync.GRADES))]):
            ttk.Label(edit, text=label).grid(row=0, column=i, sticky="w")
            box = ttk.Combobox(edit, textvariable=var, values=values, state="readonly", width=12)
            box.grid(row=1, column=i, sticky="w", padx=(0, 8))
            box.bind("<<ComboboxSelected>>", self.apply)
            self.editors.append(box)
        ttk.Button(edit, text="移除此舊片", command=self.remove).grid(row=1, column=4, padx=(6, 0))

        imp = ttk.LabelFrame(right, text="報告 Impression（唯讀）", padding=6)
        imp.grid(row=4, column=0, sticky="nsew")
        imp.rowconfigure(0, weight=1)
        imp.columnconfigure(0, weight=1)
        self.text = tk.Text(imp, height=10, wrap="word", font=("Consolas", 10))
        self.text.grid(row=0, column=0, sticky="nsew")
        self.text.configure(state="disabled")

        bottom = ttk.Frame(body)
        bottom.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Label(bottom, textvariable=self.status, foreground="#085b75", wraplength=640).pack(side="left")
        self.publish_btn = ttk.Button(bottom, text="確認並發布至共用資料夾", command=self.publish)
        self.publish_btn.pack(side="right")
        ttk.Button(bottom, text="刪除此筆", command=self.drop).pack(side="right", padx=6)
        ttk.Label(body, text=(f"本機只保留自動讀取結果（含 Impression 段落），修改只發布到共用資料夾。"
                              f"已發布的 {review.KEEP_PUBLISHED_DAYS} 天後刪除，未發布的 {review.KEEP_PENDING_DAYS} 天後刪除。"),
                  foreground="#506070").grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.reload()

    # ---------------------------------------------------------------- list

    def close(self):
        if self.busy.active:
            return
        if self.dirty and not messagebox.askyesno("放棄修改", "目前這筆有未發布的修改。確定關閉？", parent=self.win):
            return
        self.win.destroy()

    def reload(self):
        if self.busy.active:
            return
        if self.dirty and not messagebox.askyesno("放棄修改", "目前這筆有未發布的修改。確定重新整理？",
                                                  parent=self.win):
            return
        removed = review.purge()
        self.records = review.load_all()
        self.cases.delete(*self.cases.get_children())
        for i, rec in enumerate(self.records):
            result = (f"有舊片 {len(rec.priors)}" if rec.state == "found" else sync.STATES[rec.state])
            self.cases.insert("", "end", iid=str(i), tags=(rec.status,), values=(
                rec.exam, rec.pid, rec.acc, result, "已發布" if rec.status == "published" else "待審核"))
        pending = sum(r.status == "pending" for r in self.records)
        self.status.set(f"待審核 {pending} 筆。" + (f"（已清除過期資料 {removed} 筆）" if removed else ""))
        self.show(None)

    def pick(self, event=None):
        sel = self.cases.selection()
        if not sel:
            return
        rec = self.records[int(sel[0])]
        if self.current and rec.case == self.current.case:
            return
        if self.dirty and not messagebox.askyesno("放棄修改", "目前這筆有未發布的修改。確定切換？", parent=self.win):
            self.cases.selection_set(str(next(i for i, r in enumerate(self.records) if r.case == self.current.case)))
            return
        self.show(deepcopy(rec))

    def show(self, rec):
        self.current = rec
        self.dirty = False
        self.priors.delete(*self.priors.get_children())
        self.set_text("")
        for var in (self.source, self.report, self.grade):
            var.set("")
        if rec is None:
            self.header.set("請從左側選一筆。")
            self.state.set("")
            self.publish_btn.configure(state="disabled")
            return
        self.header.set(f"病歷號 {rec.pid}　單號 {rec.acc}　本次 {rec.exam}"
                        + ("　（已發布；以下為自動讀取的原始結果）" if rec.status == "published" else ""))
        self.state.set(sync.STATES[rec.state])
        self.render_priors()
        if rec.reason:
            self.set_text(f"查詢失敗：{rec.reason}")
        self.publish_btn.configure(state="normal")

    def render_priors(self, select: int | None = None):
        self.priors.delete(*self.priors.get_children())
        for i, p in enumerate(self.current.priors):
            self.priors.insert("", "end", iid=str(i), values=(
                p.taken, sync.SOURCES[p.source], sync.REPORTS[p.report],
                p.grade or ("待核對" if p.report == "reported" else "—"),
                p.auto or ("—" if p.report != "reported" else "未判讀")))
        if self.current.priors:
            target = str(select if select is not None else 0)
            self.priors.selection_set(target)
            self.pick_prior()

    def pick_prior(self, event=None):
        sel = self.priors.selection()
        if not sel or not self.current:
            return
        p = self.current.priors[int(sel[0])]
        self.source.set(sync.SOURCES[p.source])
        self.report.set(sync.REPORTS[p.report])
        self.grade.set(p.grade)
        self.set_text(p.impression or ("（此報告未找到 Impression／IMP／Conclusion 段落）"
                                       if p.report == "reported" else "（未讀取報告）"))

    def set_text(self, text):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.configure(state="disabled")

    # ---------------------------------------------------------------- edits

    @staticmethod
    def key(options, label):
        for k, v in options.items():
            if v == label:
                return k
        raise ValueError("請選擇來源和報告狀態。")

    def change_state(self, event=None):
        if not self.current:
            return
        state = self.key(sync.STATES, self.state.get())
        if state != "found" and self.current.priors:
            self.state.set(sync.STATES["found"])
            self.status.set("請先移除所有舊片，才能改為查無或查詢失敗。")
            return
        self.current.state = state
        self.dirty = True
        self.status.set("已修改，尚未發布。")

    def apply(self, event=None):
        sel = self.priors.selection()
        if not sel or not self.current:
            self.status.set("請先選一筆舊片。")
            return
        i = int(sel[0])
        p = self.current.priors[i]
        try:
            report = self.key(sync.REPORTS, self.report.get())
            grade = self.grade.get() if report == "reported" else ""
            new = review.Item(p.taken, report, grade, p.auto, p.impression, self.key(sync.SOURCES, self.source.get()))
            new.prior()
        except ValueError as e:
            self.status.set(str(e))
            return
        self.current.priors[i] = new
        self.dirty = True
        self.status.set("已修改，尚未發布。")
        self.render_priors(i)

    def remove(self):
        sel = self.priors.selection()
        if not sel or not self.current:
            return
        del self.current.priors[int(sel[0])]
        if not self.current.priors and self.current.state == "found":
            self.current.state = "none"
            self.state.set(sync.STATES["none"])
        self.dirty = True
        self.status.set("已修改，尚未發布。")
        self.render_priors()
        if not self.current.priors:
            self.set_text("")

    def drop(self):
        rec = self.current
        if not rec or not messagebox.askyesno("刪除此筆", "從本機刪除這筆待審核資料？\n（不影響共用資料夾）",
                                              parent=self.win):
            return
        review.delete(rec)
        self.dirty = False
        self.reload()

    # ---------------------------------------------------------------- publish

    def publish(self):
        rec = self.current
        folder = self.shared_folder()
        if not rec or self.busy.active:
            return
        if not folder:
            self.status.set("請先在舊片同步視窗選擇共用資料夾。")
            return
        try:
            result = rec.result()
        except ValueError as e:
            self.status.set(str(e))
            return
        graded = sum(1 for p in result.priors if p.grade)
        if not messagebox.askyesno("確認發布", (
                f"病歷號 {rec.pid}　單號 {rec.acc}　本次 {rec.exam}\n"
                f"{sync.STATES[result.state]}，舊片 {len(result.priors)} 筆，其中 {graded} 筆有 BI-RADS。\n\n"
                "已核對 Impression 與分級，確定發布到共用資料夾？"), parent=self.win):
            return
        self.attempt(deepcopy(rec), folder, confirmed=None)

    def attempt(self, rec, folder, confirmed):
        self.publish_btn.configure(state="disabled")
        self.status.set("正在發布…")

        def done(snapshot):
            self.dirty = False
            self.reload()
            self.status.set(f"已發布第 {snapshot.revision} 版。本機仍保留自動讀取的原始結果。")

        def fail(message):
            self.publish_btn.configure(state="normal")
            self.status.set(message)

        def go():
            try:
                return ("ok", review.publish(rec, folder, confirmed=confirmed))
            except review.Exists as e:
                return ("exists", e.snapshot)

        def answered(value):
            kind, snap = value
            if kind == "ok":
                done(snap)
                return
            old = snap.result
            details = "\n".join(
                f"{p.taken}  {sync.SOURCES[p.source]}  {sync.REPORTS[p.report]}  {p.grade or '—'}"
                for p in old.priors[:8])
            if len(old.priors) > 8:
                details += f"\n另有 {len(old.priors) - 8} 筆，完整內容可於舊片同步視窗查看。"
            if messagebox.askyesno("共用資料夾已有資料", (
                    f"共用資料夾已有第 {snap.revision} 版：{sync.STATES[old.state]}，舊片 {len(old.priors)} 筆。\n"
                    f"{details}\n\n要用這次審核的內容取代嗎？"), default="no", parent=self.win):
                self.attempt(rec, folder, confirmed=snap)
            else:
                fail("未發布，共用資料夾維持原樣。")

        self.busy.run(go, answered, fail, failure="發布失敗。請確認共用資料夾連線與權限。")
