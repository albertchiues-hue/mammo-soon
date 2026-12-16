"""Import and review windows for batch prior lookups (assistant PC).

ImportWindow: RIS worklist XLS -> preview (checked orders only) -> G3PACS
(PacsBatch.exe) -> local review store.
ReviewWindow: the assistant checks each case (Impression text, BI-RADS, source),
edits if needed, then publishes it to the shared folder. Nothing reaches the
shared folder from the import step.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import prior_batch as batch
from . import prior_images
from . import prior_review as review
from . import prior_sync as sync
from . import worklist_preview as preview
from .preview_window import PreviewWindow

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
        self.preview_window = None
        self.status = tk.StringVar(value="1. G3PACS 停在查詢畫面，選好「病例號」及「儀器」兩個查詢欄位。\n"
                                         "2. 選 RIS 匯出的名單（.xls），在預覽勾選要查詢的乳攝檢單。\n"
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
        if self.preview_window is not None and self.preview_window.win.winfo_exists():
            self.preview_window.show()
            return
        path = filedialog.askopenfilename(parent=self.win, title="選取 RIS 匯出的名單",
                                          filetypes=[("Excel 97–2003", "*.xls")])
        if not path:
            return
        self.start_btn.configure(state="disabled")
        self.status.set("正在讀取名單…")

        def load():
            rules, notice = preview.load_rules()
            return rules, notice, preview.read_preview(Path(path), rules)

        self.busy.run(load, self.show_preview, self.fail,
                      failure="無法讀取名單。請使用 RIS 直接匯出的 XLS。")

    def show_preview(self, value):
        rules, notice, pv = value
        self.status.set("請在預覽視窗勾選要查詢的檢單，按「確認匯入」後才會查 PACS。")
        self.preview_window = PreviewWindow(self.win, pv, rules, notice, self.query,
                                            lambda: self.fail("已取消，PACS 未動作，名單未匯入。"))

    def query(self, rows):
        """Only the checked orders reach PACS and the local review store."""
        self.status.set("正在核對 PACS 畫面…")

        def prepare():
            people = batch.patients(rows)
            if len(people) > preview.MAX_PATIENTS:
                raise ValueError(f"一次最多查詢 {preview.MAX_PATIENTS} 位病人，請分批匯出。")
            return rows, people, batch.start(people, rows)

        self.busy.run(prepare, self.ready, self.back_to_preview,
                      failure="無法啟動 PACS 查詢。請確認名單與 G3PACS 查詢畫面。")

    def back_to_preview(self, message):
        """PACS never started: show the hidden preview again with the assistant's checks."""
        self.fail(message)
        if self.preview_window is not None and self.preview_window.win.winfo_exists():
            self.preview_window.show()

    def ready(self, value):
        rows, people, (proc, ready) = value
        if not messagebox.askokcancel("確認查詢 PACS 舊片", (
                f"名單 {len(rows)} 筆，共 {len(people)} 位病人。\n\n"
                "將依名單順序在 G3PACS 以病例號＋儀器 MG 查詢每位病人（其他查詢條件會清空），"
                "找出早於本次檢查日的乳攝，預填 BI-RADS，判讀失敗時保留報告末 15 行供人工核對。"
                f"\n\n{batch.side_check(ready, rows)}\n\n"
                "完成後 PACS 停在最後一位病人。\n\n期間請勿操作 PACS。\n"
                "結果只存在本機，待審核後才發布。\n\n開始？"),
                default="cancel", parent=self.win):
            batch.cancel(proc)
            self.back_to_preview("已取消，PACS 未動作。可在預覽調整勾選後再確認匯入。")
            return
        if self.preview_window is not None:
            self.preview_window.done()
            self.preview_window = None
        progress: Queue = Queue()
        self.status.set("正在查詢 PACS 舊片…")

        def go():
            run = batch.execute(proc, people, progress.put)
            counts = review.save_batch(rows, people, run.outcomes, batch.why)
            index = {pid: i for i, (pid, _) in enumerate(people)}
            results = [run.outcomes[index[r.pid]].sides(r) for r in rows
                       if run.outcomes[index[r.pid]].state]
            return run, counts, results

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
        run, counts, results = value
        lines = [f"已存到本機待審核：有舊片 {counts['found']}、查無舊片 {counts['none']}、"
                 f"查詢失敗 {counts['failed']}（以名單筆數計）。"]
        matched = sum(1 for image, _ in results if image and not image.unknown)
        lines.append(f"本次影像側別已辨識 {matched} / {len(results)} 筆。")
        for code, n in Counter(error or "UNKNOWN" for image, error in results if not image or image.unknown).items():
            reason = prior_images.ERRORS.get(code, "有影像側別不明")
            lines.append(f"　{reason} {n} 筆，請人工核對。")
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
    COLS = ("檢查日", "病歷號", "檢查單號", "狀態", "打字員", "完成時間")
    PCOLS = ("舊片日期", "檢查結果")

    def __init__(self, master: tk.Misc, shared_folder):
        self.win = tk.Toplevel(master)
        self.win.title("Mammo Soon　｜　打字員舊片審核")
        self.win.minsize(1060, 620)
        self.shared_folder = shared_folder
        self.busy = Busy(self.win)
        self.records = []
        self.snapshots = {}
        self.errors = set()
        self.folder = None
        self.current = self.index = None
        self.dirty = False
        self.sort_col, self.descending = None, False
        self.status = tk.StringVar()
        self.header = tk.StringVar()
        self.counts = tk.StringVar()
        self.assistant = tk.StringVar(value=sync.assistant())
        self.view = tk.StringVar(value="全部")
        self.state = tk.StringVar()
        self.grade = tk.StringVar()
        self.taken = tk.StringVar()
        self.manual = tk.StringVar(value=review.MANUAL[0])
        self.surgery = {side: tk.BooleanVar() for side in sync.SIDES}
        self.mastectomy = {side: tk.BooleanVar() for side in sync.SIDES}
        self.history_buttons = {}
        self.history_note = tk.StringVar()
        self.image_conflicts = set()
        self.masses = {site: tk.BooleanVar() for site in sync.SITES}
        self.history = tk.StringVar()
        self.warning = tk.StringVar()

        body = ttk.Frame(self.win, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(1, weight=1)
        top = ttk.Frame(body)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        ttk.Label(top, text="舊片審核", font=(FONT, 15, "bold")).pack(side="left")
        ttk.Label(top, textvariable=self.counts, foreground="#085b75").pack(side="left", padx=16)
        ttk.Button(top, text="重新整理", command=self.reload).pack(side="right")
        self.who = ttk.Combobox(top, textvariable=self.assistant, state="readonly",
                                values=sync.ASSISTANTS, width=9)
        self.who.pack(side="right", padx=(4, 14))
        self.who.bind("<<ComboboxSelected>>", self.remember)
        ttk.Label(top, text="目前打字員").pack(side="right")
        self.filter = ttk.Combobox(top, textvariable=self.view, width=10, state="readonly",
                                    values=("全部", "待處理", "已完成", *sync.ASSISTANTS))
        self.filter.pack(side="left")
        self.filter.bind("<<ComboboxSelected>>", self.filter_changed)
        self.last_filter = self.view.get()

        left = ttk.Frame(body)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.cases = ttk.Treeview(left, columns=self.COLS, show="headings", selectmode="browse", height=14)
        for i, w in enumerate((92, 80, 132, 78, 78, 118)):
            self.cases.heading(self.COLS[i], text=self.COLS[i], command=lambda i=i: self.sort(i))
            self.cases.column(self.COLS[i], width=w, anchor="center", minwidth=65)
        self.cases.tag_configure("done", foreground="#146453", background="#e8f5ee")
        self.cases.tag_configure("warn", foreground="#984600", background="#fff3de")
        self.cases.grid(row=0, column=0, sticky="nsew")
        sc = ttk.Scrollbar(left, command=self.cases.yview)
        sc.grid(row=0, column=1, sticky="ns")
        self.cases.configure(yscrollcommand=sc.set)
        self.cases.bind("<<TreeviewSelect>>", self.pick)
        ttk.Label(left, text="點欄名排序　｜　綠色已完成，橘色請核對", foreground="#506070").grid(
            row=1, column=0, sticky="w", pady=5)
        history = ttk.Frame(left)
        history.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        for col in (1, 2):
            history.columnconfigure(col, weight=1, uniform="side")
        for row, (key, caption, variables, color) in enumerate((
                ("surgery", "手術史", self.surgery, "#06685f"),
                ("mastectomy", "全乳切除", self.mastectomy, "#92430b"))):
            ttk.Label(history, text=caption, font=(FONT, 13, "bold"), foreground=color).grid(
                row=row, column=0, sticky="w", padx=(2, 14))
            for col, (side, var) in enumerate(variables.items(), start=1):
                button = tk.Checkbutton(
                    history, variable=var, indicatoron=False, font=(FONT, 13, "bold"),
                    anchor="center", cursor="hand2", padx=10, pady=7, borderwidth=1,
                    background="#f3f6fa", selectcolor=color, relief="raised",
                    command=lambda k=key: self.history_changed(k))
                button.grid(row=row, column=col, sticky="ew", padx=4, pady=3)
                self.history_buttons[key, side] = button
        ttk.Label(history, text="依本次影像預選，可手動更改。部分切除只勾手術史。", foreground="#506070").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(history, textvariable=self.history_note, wraplength=500,
                  foreground="#86420e", font=(FONT, 10, "bold")).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

        right = ttk.Frame(body)
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(6, weight=1)
        ttk.Label(right, textvariable=self.header, font=(FONT, 11, "bold"), wraplength=510).grid(
            row=0, column=0, sticky="w")
        bar = ttk.Frame(right)
        bar.grid(row=1, column=0, sticky="ew", pady=5)
        self.state_box = ttk.Combobox(bar, textvariable=self.state, state="readonly", width=11)
        self.state_box.pack(side="left")
        self.state_box.bind("<<ComboboxSelected>>", self.change_state)
        ttk.Label(bar, textvariable=self.history).pack(side="left", padx=8)
        ttk.Label(bar, textvariable=self.warning, foreground="#a04500", wraplength=255).pack(side="right")

        self.priors = ttk.Treeview(right, columns=self.PCOLS, show="headings", selectmode="browse", height=3)
        for c in self.PCOLS:
            self.priors.heading(c, text=c)
            self.priors.column(c, width=100, anchor="center")
        self.priors.grid(row=2, column=0, sticky="ew")
        self.priors.bind("<<TreeviewSelect>>", self.pick_prior)
        edit = ttk.Frame(right)
        edit.grid(row=3, column=0, sticky="ew", pady=6)
        ttk.Label(edit, text="選取列結果").grid(row=0, column=0)
        self.result_box = ttk.Combobox(edit, textvariable=self.grade, values=sync.CHOICES,
                                       state="readonly", width=14)
        self.result_box.grid(row=0, column=1, padx=8)
        self.result_box.bind("<<ComboboxSelected>>", self.apply)
        self.remove_btn = ttk.Button(edit, text="移除選取列", command=self.remove)
        self.remove_btn.grid(row=0, column=2)
        add = ttk.Frame(right)
        add.grid(row=4, column=0, sticky="ew", pady=5)
        ttk.Label(add, text="補登日期 YYYYMMDD").pack(side="left")
        self.date_entry = ttk.Entry(add, textvariable=self.taken, width=12)
        self.date_entry.pack(side="left", padx=6)
        self.manual_box = ttk.Combobox(add, textvariable=self.manual, values=review.MANUAL,
                                       state="readonly", width=11)
        self.manual_box.pack(side="left")
        ttk.Button(add, text="加入舊片", command=self.add).pack(side="left", padx=6)
        sites = ttk.LabelFrame(right, text="腫塊位置　可複選", padding=6)
        sites.grid(row=5, column=0, sticky="ew", pady=5)
        self.map = tk.Canvas(sites, width=428, height=148, background="#f6f9fb",
                             highlightthickness=0, cursor="hand2")
        self.map.pack(anchor="center")
        self.map.bind("<Button-1>", self.toggle_site)
        imp = ttk.LabelFrame(right, text="PACS Impression（唯讀）", padding=5)
        imp.grid(row=6, column=0, sticky="nsew")
        self.review_notice = tk.StringVar()
        ttk.Label(imp, textvariable=self.review_notice, foreground="#a04500",
                  font=(FONT, 10, "bold")).pack(anchor="w")
        self.text = tk.Text(imp, height=5, width=45, wrap="word", font=("Consolas", 10), state="disabled")
        scroll = ttk.Scrollbar(imp, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(fill="both", expand=True)
        bottom = ttk.Frame(body)
        bottom.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Label(bottom, textvariable=self.status, foreground="#085b75", wraplength=670).pack(side="left")
        self.publish_btn = ttk.Button(bottom, text="完成並傳至 NAS　Enter →", command=self.publish)
        self.publish_btn.pack(side="right")
        ttk.Button(bottom, text="刪除本機這筆", command=self.drop).pack(side="right", padx=8)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.enter_case = None
        for key in ("Return", "KP_Enter"):
            self.win.bind(f"<KeyPress-{key}>", self.enter)
            self.win.bind(f"<KeyRelease-{key}>", self.release)
        self.reload()

    def remember(self, event=None):
        try:
            sync.remember(self.assistant.get())
        except OSError:
            self.status.set("無法記住打字員，下次開啟請重新選擇。")

    def discard(self):
        return not self.busy.active and (not (self.dirty or self.taken.get().strip()) or
            messagebox.askyesno("放棄修改", "目前這筆尚未發布，確定放棄修改？", parent=self.win))

    def close(self):
        if self.discard():
            self.win.destroy()

    def reload(self):
        if not self.discard():
            return
        review.purge()
        self.records = review.load_all()
        self.image_conflicts = {key for key, n in Counter(r.study_key for r in self.records).items()
                                if key and n > 1}
        self.counts.set("")
        self.folder = self.shared_folder()
        self.snapshots, self.errors = {}, set()
        self.cases.delete(*self.cases.get_children())
        self.show(None)
        if not self.folder:
            self.status.set("請先在主視窗設定共用資料夾，再重新整理。")
            return
        folder = self.folder
        cases = [r.case for r in self.records]
        self.status.set("正在核對 NAS 完成紀錄…")

        def loaded(data):
            self.snapshots, self.errors = data
            self.redraw()
            self.cases.focus_set()
            self.status.set("請核對資料，按 Enter 儲存並前往下一筆。" if not self.errors else
                            "部分 NAS 紀錄無法核對，橘色異常列無法發布，請確認後重新整理。")

        self.busy.run(lambda: sync.scan(folder, cases), loaded, self.status.set,
                      failure="無法連線 NAS，請重新整理。")

    def row(self, i):
        r = self.records[i]
        snap = self.snapshots.get(r.case.key)
        done = snap and snap.completion
        if done:
            label, tag = "已完成", "done"
        elif r.case.key in self.errors:
            label, tag = "NAS 異常", "warn"
        elif r.state == "failed":
            label, tag = "查詢失敗", "warn"
        else:
            label, tag = "待處理", ""
        return (r.exam, r.pid, r.acc, label, done.assistant if done else "",
                done.at.replace("T", " ") if done else ""), tag

    def filter_changed(self, event=None):
        if not self.discard():
            self.view.set(self.last_filter)
            return
        self.last_filter = self.view.get()
        self.redraw()

    def sort(self, col):
        if self.busy.active:
            return
        self.descending = col == self.sort_col and not self.descending
        self.sort_col = col
        for i, label in enumerate(self.COLS):
            arrow = (" ▼" if self.descending else " ▲") if i == col else ""
            self.cases.heading(label, text=label + arrow)
        self.redraw(keep=True)

    def redraw(self, keep=False, after=None):
        rows = [(str(i), *self.row(i)) for i in range(len(self.records))]
        done = sum(tag == "done" for _, _, tag in rows)
        self.counts.set(f"待處理 {len(rows)-done-len(self.errors)}　已完成 {done}　異常 {len(self.errors)}")
        if self.sort_col is not None:
            rows.sort(key=lambda x: x[1][self.sort_col], reverse=self.descending)
        self.cases.delete(*self.cases.get_children())
        visible, pending = [], []
        view = self.view.get()
        for iid, values, tag in rows:
            if view not in ("全部", values[4], "已完成" if tag == "done" else "待處理"):
                continue
            self.cases.insert("", "end", iid=iid, tags=(tag,), values=(*values[:5], values[5][5:16]))
            visible.append(iid)
            if tag != "done" and values[3] != "NAS 異常":
                pending.append(iid)
        if keep:
            target = self.index
        elif after is not None:
            target = next((iid for iid in after if iid in pending), None)
        else:
            target = next(iter(pending or visible), None)
        if target is not None:
            self.select(target)
        if not keep:
            self.show(target)

    def select(self, iid):
        self.cases.selection_set(iid)
        self.cases.focus(iid)
        self.cases.see(iid)

    def pick(self, event=None):
        sel = self.cases.selection()
        if not sel or sel[0] == self.index:
            return
        if not self.discard():
            if self.index is not None:
                self.select(self.index)
            return
        self.show(sel[0])

    @staticmethod
    def image_label(image):
        if image.unknown:
            return image.label + "　請核對側別"
        if image.suggested:
            return image.label + "　預選" + sync.SIDES[image.suggested[0]] + "切除，請核對"
        return image.label + "　雙側均有影像"

    def show(self, iid):
        self.enter_case = None
        self.index = iid
        self.current = None
        self.taken.set("")
        self.manual.set(review.MANUAL[0])
        self.dirty = False
        self.history_note.set("")
        self.warning.set("")
        self.publish_btn.configure(state="disabled")
        self.header.set("請從左側選一筆。")
        if iid is not None:
            original = self.records[int(iid)]
            if original.case.key in self.errors:
                self.header.set("NAS 資料異常，請核對日期與檔案。")
            else:
                snap = self.snapshots.get(original.case.key)
                image = original.images
                if (original.study_key == "conflict" or original.study_key in self.image_conflicts
                        or (image and not original.matches(image))):
                    image = None
                    self.history_note.set("影像與本次檢查無法唯一配對，請核對。")
                elif not image:
                    reason = prior_images.ERRORS.get(original.image_error, "尚無本次影像統計")
                    self.history_note.set(reason + "，請核對切除側別。")
                elif snap and (snap.completion or snap.result and snap.result.mastectomy):
                    self.history_note.set(image.label + "　保留 NAS 紀錄")
                else:
                    self.history_note.set(self.image_label(image))
                rec = self.current = original.for_review(snap, image)
                self.header.set(f"{rec.pid}　{rec.acc}　{rec.exam}")
                if rec.state == "failed":
                    self.warning.set(rec.reason or "PACS 查詢失敗")
                elif snap and snap.completion:
                    self.warning.set(f"已載入 NAS 第 {snap.revision} 版")
                self.publish_btn.configure(state="normal")
        for side, var in self.surgery.items():
            var.set(bool(self.current and side in self.current.surgery))
        for side, var in self.mastectomy.items():
            var.set(bool(self.current and side in self.current.mastectomy))
        self.render_history()
        for site, var in self.masses.items():
            var.set(bool(self.current and site in self.current.masses))
        self.draw_sites()
        self.render_priors()

    def history_changed(self, key):
        if key == "mastectomy":
            note = self.history_note.get().split("　預選")[0]
            if "已手動調整" not in note:
                self.history_note.set(note + "　已手動調整")
        self.modified()
        self.render_history()

    def render_history(self):
        for (key, side), button in self.history_buttons.items():
            selected = getattr(self, key)[side].get()
            fg = "white" if selected else "#293e50"
            button.configure(text=("☑  " if selected else "☐  ") + sync.SIDES[side],
                             state="normal" if self.current else "disabled",
                             foreground=fg, activeforeground=fg,
                             activebackground=button.cget("selectcolor") if selected else "#dbe9f3")

    def draw_sites(self):
        canvas = self.map
        canvas.delete("all")
        for side, cx, title, tx in (("R", 120, "右", 24), ("L", 308, "左", 404)):
            canvas.create_text(tx, 74, text=title, tags="side", fill="#234860", font=(FONT, 15, "bold"))
            # Facing the patient, the outer quadrants lie at the two screen edges.
            codes = ("UI", "UO", "LO", "LI") if side == "R" else ("UO", "UI", "LI", "LO")
            for i, code in enumerate((*codes, "C")):
                key = side + code
                selected = self.masses[key].get()
                colors = dict(fill="#09756e" if selected else "#e2eef5", outline="#7596aa", width=2)
                if code == "C":
                    canvas.create_oval(cx-21, 53, cx+21, 95, tags=key, **colors)
                    x, y = cx, 74
                else:
                    canvas.create_arc(cx-70, 4, cx+70, 144, start=i*90, extent=90, tags=key, **colors)
                    x, y = cx + (31 if i in (0, 3) else -31), 74 + (-31 if i < 2 else 31)
                canvas.create_text(x, y, text=sync.SITES[key][2:], tags=key,
                                   font=(FONT, 10, "bold"), fill="white" if selected else "#234860")

    def toggle_site(self, event):
        if not self.current or self.busy.active:
            return
        hits = self.map.find_overlapping(event.x, event.y, event.x, event.y)
        if hits:
            key = self.map.gettags(hits[-1])[0]
            if key in self.masses:
                self.masses[key].set(not self.masses[key].get())
                self.draw_sites()
                self.modified()

    def render_priors(self, select=0):
        rec = self.current
        self.priors.delete(*self.priors.get_children())
        items = rec.priors if rec else []
        self.state.set(sync.STATES[rec.state] if rec else "")
        self.state_box.configure(state="readonly" if rec and not items else "disabled",
                                 values=(sync.STATES["first"], sync.STATES["none"]))
        self.history.set(f"顯示 {min(3, len(items))} / {len(items)} 筆" if items else "")
        self.remove_btn.configure(state="normal" if items else "disabled")
        self.result_box.configure(state="readonly" if items else "disabled")
        for i, p in enumerate(items[:3]):
            self.priors.insert("", "end", iid=str(i), values=(p.taken, p.prior().label))
        if items:
            self.priors.selection_set(str(select))
            self.pick_prior()
        else:
            self.grade.set("")
            self.set_text("")

    def pick_prior(self, event=None):
        sel = self.priors.selection()
        if not sel or not self.current:
            return
        p = self.current.priors[int(sel[0])]
        self.grade.set(p.prior().label)
        original = next((item for item in self.records[int(self.index)].priors
                         if item.taken == p.taken), None)
        if original is None:
            self.set_text("（手動補登，無 PACS 報告）")
        elif original.auto:
            self.set_text(original.impression or "（無 PACS Impression）")
        elif original.report == "reported":
            self.set_text(original.impression or "本機沒有可顯示的報告文字，請至 PACS 查閱。",
                          "請人工核對　｜　BI-RADS 未能自動判讀")
        else:
            self.set_text("（未讀到 PACS 報告）")

    def set_text(self, text, notice=""):
        self.review_notice.set(notice)
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.yview_moveto(0)
        self.text.configure(state="disabled")

    def modified(self):
        self.dirty = True
        self.status.set("已修改，尚未發布。")

    def change_state(self, event=None):
        if self.current and not self.current.priors:
            self.current.state = "first" if self.state.get() == sync.STATES["first"] else "none"
            self.warning.set("")
            self.modified()

    def apply(self, event=None):
        sel = self.priors.selection()
        if not sel or not self.current:
            return
        i = int(sel[0])
        p = self.current.priors[i]
        source = p.source if p.report == "reported" else "unknown"
        row = sync.Prior.from_label(p.taken, self.grade.get(), source)
        p.source, p.report, p.grade = row.source, row.report, row.grade
        self.modified()
        self.render_priors(i)

    def add(self):
        if not self.current or self.busy.active:
            return False
        try:
            self.current.insert(self.taken.get(), self.manual.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return False
        self.taken.set("")
        self.manual.set(review.MANUAL[0])
        self.warning.set("")
        self.modified()
        self.render_priors()
        if len(self.current.priors) > 3:
            self.status.set("已加入。只顯示最近三筆，較早資料一併儲存。")
        return True

    def remove(self):
        sel = self.priors.selection()
        if not sel or not self.current:
            return
        del self.current.priors[int(sel[0])]
        if not self.current.priors:
            self.current.state = "first"
        self.modified()
        self.render_priors()

    def drop(self):
        rec = self.current
        if not rec or self.busy.active or not messagebox.askyesno(
                "刪除此筆", "從本機刪除這筆審核資料？（不影響 NAS）", parent=self.win):
            return
        review.delete(rec)
        self.dirty = False
        self.taken.set("")
        self.reload()

    def enter(self, event):
        # Windows repeats KeyPress while held. Require one release per patient.
        if not self.busy.active and self.enter_case is None:
            self.enter_case = self.current
        return "break"

    def release(self, event):
        case, self.enter_case = self.enter_case, None
        if case is not None and case is self.current:
            self.publish()
        return "break"

    def publish(self):
        rec, folder = self.current, self.folder
        if not rec or self.busy.active:
            return
        if folder != self.shared_folder() or not folder:
            self.status.set("同步資料夾已變更，請重新整理。")
            return
        name = self.assistant.get()
        if name not in sync.ASSISTANTS:
            self.status.set("請先在右上角選擇打字員。")
            self.who.focus_set()
            return
        if self.taken.get().strip() and not self.add():
            return
        if self.manual.get() != review.MANUAL[0]:
            self.status.set("請輸入補登日期。")
            return
        if rec.state == "failed":
            self.status.set("查詢失敗，請確認後補登舊片或選擇首篩／無舊片。")
            return
        rec.surgery = tuple(side for side, var in self.surgery.items() if var.get())
        rec.mastectomy = tuple(side for side, var in self.mastectomy.items() if var.get())
        rec.masses = tuple(site for site, var in self.masses.items() if var.get())
        try:
            rec.result()
        except ValueError as exc:
            self.status.set(str(exc))
            return
        base = self.snapshots.get(rec.case.key, sync.Snapshot(rec.case))
        if base.completion and not messagebox.askyesno(
                "確認更正", f"{rec.pid}　{rec.acc} 已有第 {base.revision} 版。\n"
                "確定更新 NAS？首次完成的打字員和時間將保留。", default="no", parent=self.win):
            return
        order = list(self.cases.get_children())
        position = order.index(self.index)
        following = order[position+1:] + order[:position]
        self.status.set("正在發布至 NAS…")
        self.win.attributes("-disabled", True)

        def done(snapshot):
            self.win.attributes("-disabled", False)
            self.snapshots[snapshot.case.key] = snapshot
            self.redraw(after=following)
            self.cases.focus_set()
            self.status.set(f"{rec.pid} 已發布第 {snapshot.revision} 版。" +
                            ("已選下一筆。" if self.current else "目前清單沒有其他可處理的個案。"))

        def fail(message):
            self.win.attributes("-disabled", False)
            self.status.set(message)

        self.busy.run(lambda: review.publish(rec, folder, overwrite=True, assistant=name, expected=base),
                      done, fail, failure="發布失敗。請確認 NAS 連線與權限，重新整理核對。")
