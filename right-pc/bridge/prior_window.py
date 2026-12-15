"""Standalone assistant and physician review window. No bridge or RIS calls."""
from __future__ import annotations

from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import prior_batch as batch
from . import prior_sync as sync


class PriorWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Mammo Soon　｜　舊片同步")
        root.minsize(750, 500)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        root.option_add("*Font", "{Microsoft JhengHei UI} 10")
        style = ttk.Style()
        style.configure("Treeview", rowheight=29, font=("Microsoft JhengHei UI", 10))
        self.folder = None
        self.base = None
        self.dirty = False
        self.rows = []
        self.busy = False
        self.status = tk.StringVar(value="選擇兩台電腦都能存取的院內資料夾。")
        self.location = tk.StringVar(value="未設定同步資料夾")
        self.fields = [tk.StringVar() for _ in range(3)]
        self.state = tk.StringVar()
        self.taken = tk.StringVar()
        self.source = tk.StringVar()
        self.report = tk.StringVar()
        self.grade = tk.StringVar()

        body = ttk.Frame(root, padding=18)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(4, weight=1)
        def line(row):
            frame = ttk.Frame(body)
            frame.grid(row=row, column=0, sticky="ew", pady=5)
            return frame

        top = line(0)
        ttk.Label(top, text="乳攝舊片", font=("Microsoft JhengHei UI", 16, "bold")).pack(side="left")
        ttk.Button(top, text="停用同步", command=self.disable).pack(side="right")
        ttk.Button(top, text="選擇資料夾…", command=self.choose).pack(side="right", padx=6)
        ttk.Button(top, text="匯入名單查舊片…", command=self.batch).pack(side="right")
        ttk.Label(body, textvariable=self.location, foreground="#506070", wraplength=690).grid(
            row=1, column=0, sticky="w")
        case = line(2)
        self.inputs = []
        for col, (var, label, width) in enumerate(zip(self.fields,
                ("病歷號", "本次檢查單號", "本次攝影日 YYYYMMDD"), (16, 23, 19))):
            case.columnconfigure(col, weight=1)
            ttk.Label(case, text=label).grid(row=0, column=col, sticky="w")
            entry = ttk.Entry(case, textvariable=var, width=width)
            entry.grid(row=1, column=col, sticky="ew", padx=(0, 8))
            self.inputs.append(entry)
        self.load_btn = ttk.Button(case, text="載入", command=self.load)
        self.load_btn.grid(row=1, column=3)
        ttk.Button(case, text="清空換人", command=self.clear).grid(row=1, column=4, padx=(6, 0))
        bar = line(3)
        ttk.Label(bar, text="查詢結果").pack(side="left")
        self.state_box = ttk.Combobox(bar, state="disabled", textvariable=self.state,
                                      values=list(sync.STATES.values()), width=16)
        self.state_box.pack(side="left", padx=8)
        self.state_box.bind("<<ComboboxSelected>>", self.change_state)
        self.remove_btn = ttk.Button(bar, text="移除選取列", command=self.remove)
        self.remove_btn.pack(side="right")
        table = line(4)
        table.grid(sticky="nsew")
        cols = ("舊片攝影日", "來源", "報告狀態", "BI-RADS")
        self.tree = ttk.Treeview(table, columns=cols, show="headings", height=6, selectmode="browse")
        for label in cols:
            self.tree.heading(label, text=label)
            self.tree.column(label, width=145, anchor="center")
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        edit = line(5)
        self.editors = []
        for i, (label, var, values) in enumerate([
            ("舊片日期 YYYYMMDD", self.taken, None),
            ("來源", self.source, list(sync.SOURCES.values())),
            ("報告狀態", self.report, list(sync.REPORTS.values())),
            ("BI-RADS（可留空）", self.grade, sync.GRADES),
        ]):
            edit.columnconfigure(i, weight=1)
            ttk.Label(edit, text=label).grid(row=0, column=i, sticky="w")
            widget = (ttk.Entry(edit, textvariable=var, width=18) if values is None else
                      ttk.Combobox(edit, textvariable=var, values=values, width=14))
            widget.grid(row=1, column=i, sticky="ew", padx=(0, 8))
            self.editors.append(widget)
        self.editors[2].bind("<<ComboboxSelected>>", self.grade_state)
        self.add_btn = ttk.Button(edit, text="加入舊片", command=self.add)
        self.add_btn.grid(row=1, column=4)
        ttk.Button(edit, text="清除輸入", command=self.clear_editor).grid(row=1, column=5, padx=(5, 0))
        ttk.Separator(body).grid(row=6, column=0, sticky="ew", pady=8)
        bottom = line(7)
        self.save_btn = ttk.Button(bottom, text="發布至共用資料夾", command=self.save)
        self.save_btn.pack(side="right")
        ttk.Label(bottom, textvariable=self.status, foreground="#085b75", wraplength=540).pack(side="left")
        ttk.Label(body, text="僅供人工覆核。未讀到資料不代表無舊片。此處不會寫入 RIS。",
                  foreground="#506070").grid(row=8, column=0, sticky="w")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.reset()
        try:
            folder = sync.configured_folder()
        except (ValueError, OSError):
            self.status.set("無法讀取設定，請重選資料夾。")
        else:
            if folder:
                self.connect(folder, remember=False)

    def run(self, fn, done, message="正在存取共用資料夾…",
            failure="同步失敗。請確認連線與權限，重新載入以核對發布狀態。", progress=None):
        # Never do network filesystem I/O in the event loop. Lock inputs while
        # in flight so that late responses cannot appear under another case.
        self.busy = True
        self.status.set(message)
        states = []
        def freeze(widget):
            if isinstance(widget, (ttk.Entry, ttk.Button)):
                states.append((widget, widget.cget("state")))
                widget.configure(state="disabled")
            for child in widget.winfo_children():
                freeze(child)
        freeze(self.root)
        q = Queue()
        def worker():
            try:
                q.put((fn(), None))
            except ValueError as e:
                q.put((None, str(e)))
            except Exception:
                q.put((None, failure))
        def poll():
            if progress is not None:
                try:
                    while True:
                        self.status.set(progress.get_nowait())
                except Empty:
                    pass
            try:
                value, err = q.get_nowait()
            except Empty:
                self.root.after(80, poll)
                return
            self.busy = False
            for widget, state in states:
                widget.configure(state=state)
            if err:
                self.status.set(err)
            else:
                done(value)
        threading.Thread(target=worker, daemon=True).start()
        self.root.after(80, poll)

    def discard(self):
        return not self.busy and (not (self.dirty or self.pending()) or
            messagebox.askyesno("放棄修改", "尚有未發布資料。確定放棄？", parent=self.root))

    def close(self):
        if self.discard():
            self.root.destroy()

    def choose(self):
        path = filedialog.askdirectory(parent=self.root, mustexist=True, title="選擇院內專用共用資料夾")
        if path and self.discard():
            self.connect(Path(path), remember=True)

    def connect(self, folder, remember):
        self.reset()
        self.folder = None
        self.location.set("尚未連線")
        def open_folder():
            count = len(sync.index(folder))
            if remember:
                sync.configure(folder)
            return count
        def ready(count):
            self.folder = folder
            self.location.set(str(folder))
            self.status.set(f"索引共 {count} 筆本次檢查。請輸入資料後載入。")
        self.run(open_folder, ready)

    def disable(self):
        if self.discard():
            try:
                sync.configure(None)
            except OSError:
                self.status.set("無法儲存設定，停用失敗。")
                return
            self.folder = None
            self.reset()
            self.location.set("未設定同步資料夾")
            self.status.set("本機已停用，共用檔案維持原樣。")

    def reset(self):
        self.base = None
        self.dirty = False
        self.rows = []
        self.state.set("")
        self.clear_editor()
        for field, widget in zip(self.fields, self.inputs):
            field.set("")
            widget.configure(state="normal")
        self.load_btn.configure(text="載入")
        self.render()

    def clear(self):
        if self.discard():
            self.reset()
            self.status.set("已清空畫面。")
            self.inputs[0].focus_set()

    def load(self):
        if not self.folder:
            self.status.set("請先選擇可用的資料夾。")
            return
        try:
            case = sync.Case.identify(*(field.get() for field in self.fields))
        except ValueError as exc:
            self.status.set(str(exc))
            return
        if self.discard():
            folder = self.folder
            self.base = None
            self.rows = []
            self.dirty = False
            self.state.set("")
            self.clear_editor()
            self.render()
            self.run(lambda: sync.read(folder, case), self.display)

    def display(self, snapshot):
        self.base = snapshot
        for entry in self.inputs:
            entry.configure(state="readonly")
        self.load_btn.configure(text="重新載入")
        self.dirty = False
        result = snapshot.result
        self.rows = list(result.priors) if result else []
        self.state.set(sync.STATES[result.state] if result else "")
        self.status.set(f"已載入第 {snapshot.revision} 版，請核對。" if result else "尚無同步紀錄。")
        self.render()

    def render(self):
        self.tree.delete(*self.tree.get_children())
        for i, row in enumerate(self.rows):
            grade = row.grade or ("待核對" if row.report == "reported" else "—")
            self.tree.insert("", "end", iid=str(i), values=(
                row.taken, sync.SOURCES[row.source], sync.REPORTS[row.report], grade))
        self.state_box.configure(state="readonly" if self.base else "disabled")
        self.remove_btn.configure(state="normal" if self.rows else "disabled")
        self.save_btn.configure(state="normal" if self.base and self.dirty else "disabled")
        for i, widget in enumerate(self.editors):
            widget.configure(state=("readonly" if i else "normal") if self.base else "disabled")
        self.add_btn.configure(state="normal" if self.base else "disabled")
        self.grade_state()

    def grade_state(self, event=None):
        active = self.base and self.report.get() == sync.REPORTS["reported"]
        if not active:
            self.grade.set("")
        self.editors[3].configure(state="readonly" if active else "disabled")

    def pending(self):
        return any(v.get() for v in (self.taken, self.source, self.report, self.grade))

    def clear_editor(self):
        for var in (self.taken, self.source, self.report, self.grade):
            var.set("")
        self.grade_state()

    def change_state(self, event=None):
        if self.rows and self.state.get() != sync.STATES["found"]:
            self.state.set(sync.STATES["found"])
            self.status.set("請先移除舊片清單。")
            return
        self.dirty = True
        self.status.set("尚未發布。")
        self.render()

    @staticmethod
    def key(options, var):
        for key, label in options.items():
            if var.get() == label:
                return key
        raise ValueError("請選擇查詢結果、來源和報告狀態。")

    def add(self):
        try:
            row = sync.Prior(sync.day(self.taken.get().strip()), self.key(sync.SOURCES, self.source),
                             self.key(sync.REPORTS, self.report), self.grade.get())
            sync.Result("found", (*self.rows, row)).validate(self.base.case)
        except ValueError as exc:
            self.status.set(str(exc))
            return
        self.rows.append(row)
        self.rows.sort(key=lambda p: p.taken, reverse=True)
        self.clear_editor()
        self.state.set(sync.STATES["found"])
        self.change_state()

    def remove(self):
        selected = self.tree.selection()
        if selected:
            del self.rows[int(selected[0])]
            if not self.rows:
                self.state.set("")
            self.change_state()

    def save(self):
        if self.pending():
            self.status.set("尚有未加入的舊片，請先按「加入舊片」。")
            return
        base, folder = self.base, self.folder
        try:
            result = sync.Result(self.key(sync.STATES, self.state), tuple(self.rows))
            result.validate(base.case)
        except ValueError as exc:
            self.status.set(str(exc))
            return
        if not messagebox.askyesno("確認發布", f"請核對本次病歷號、單號及日期。\n"
                f"{self.state.get()}，共 {len(self.rows)} 筆舊片。確定發布至所選資料夾？",
                parent=self.root):
            return
        def saved(snapshot):
            self.display(snapshot)
            self.status.set(f"已同步第 {snapshot.revision} 版。")
        self.run(lambda: sync.publish(folder, base, result), saved)

    # ------------------------------------------------ worklist -> PACS -> folder

    def batch(self):
        if self.busy:
            return
        if not self.folder:
            self.status.set("請先選擇同步資料夾。")
            return
        if not self.discard():
            return
        path = filedialog.askopenfilename(parent=self.root, title="選取 RIS 匯出的待報告名單",
                                          filetypes=[("Excel 97–2003", "*.xls")])
        if not path:
            return
        self.reset()
        folder = self.folder

        def prepare():
            rows = batch.worklist(Path(path))
            people = batch.patients(rows)
            return rows, people, batch.start(people)

        def ready(value):
            rows, people, proc = value
            if not messagebox.askokcancel("確認查詢 PACS 舊片", (
                    f"名單 {len(rows)} 筆，共 {len(people)} 位病人。\n\n"
                    "將依名單順序在 G3PACS 以病例號＋儀器 MG 查詢每位病人（其他查詢條件會清空），"
                    "找出早於本次檢查日的乳攝，讀取報告並辨識 BI-RADS。"
                    "完成後 PACS 停在最後一位病人。\n\n期間請勿操作 PACS。\n"
                    f"結果寫入：{folder}\n已有資料的個案不會被覆蓋。\n\n開始？"),
                    default="cancel", parent=self.root):
                batch.cancel(proc)
                self.status.set("已取消，PACS 未動作。")
                return
            progress = Queue()
            def go():
                run = batch.execute(proc, people, progress.put)
                progress.put("正在寫入同步資料夾…")
                return run, batch.publish_all(folder, rows, people, run.outcomes)
            self.run(go, finished, message="正在查詢 PACS 舊片…",
                     failure="查詢中斷，請核對同步資料夾。",
                     progress=progress)

        def finished(value):
            run, tally = value
            lines = [f"有舊片 {tally.found}、查無舊片 {tally.none}、查詢失敗 {tally.failed}（以名單筆數計）。"]
            for label, n in batch.reasons(run.outcomes).items():
                lines.append(f"　查詢失敗 {n} 位：{label}")
            if tally.kept:
                lines.append(f"{tally.kept} 筆已有資料，未覆蓋。")
            if tally.errors:
                lines.append(f"{tally.errors} 筆無法寫入，請核對。")
            lines.append(f"自動判讀 BI-RADS {tally.graded} 筆，請人工核對。")
            if run.stop:
                lines.append(f"批次提前停止：{run.stop}")
            text = "\n".join(lines)
            self.status.set(text)
            (messagebox.showwarning if run.stop else messagebox.showinfo)(
                "PACS 舊片查詢完成", text, parent=self.root)

        self.run(prepare, ready, message="正在讀取名單並核對 PACS 畫面…",
                 failure="無法啟動 PACS 查詢。請確認名單與 G3PACS 查詢畫面。")


def main():
    root = tk.Tk()
    PriorWindow(root)
    root.mainloop()
