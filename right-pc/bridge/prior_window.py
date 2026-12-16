"""Standalone assistant and physician review window. No bridge or RIS calls."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import prior_review_window as review_window
from .prior_progress import ProgressWindow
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
        self.imports = None
        self.reviews = None
        self.progress = None
        self.details = tk.StringVar()
        self.status = tk.StringVar(value="選擇兩台電腦都能存取的院內資料夾。")
        self.location = tk.StringVar(value="未設定同步資料夾")
        self.fields = [tk.StringVar() for _ in range(3)]
        self.state = tk.StringVar()
        self.taken = tk.StringVar()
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
        ttk.Button(top, text="進度與月統計", command=self.track).pack(side="right", padx=6)
        ttk.Button(top, text="舊片審核", command=self.review).pack(side="right")
        ttk.Button(top, text="匯入名單查舊片…", command=self.batch).pack(side="right", padx=(0, 6))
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
        ttk.Label(bar, textvariable=self.details, wraplength=365, foreground="#085b75").pack(side="left")
        self.remove_btn = ttk.Button(bar, text="移除選取列", command=self.remove)
        self.remove_btn.pack(side="right")
        table = line(4)
        table.grid(sticky="nsew")
        cols = ("舊片攝影日", "檢查結果")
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
            ("檢查結果", self.grade, sync.CHOICES),
        ]):
            edit.columnconfigure(i, weight=1)
            ttk.Label(edit, text=label).grid(row=0, column=i, sticky="w")
            widget = (ttk.Entry(edit, textvariable=var, width=18) if values is None else
                      ttk.Combobox(edit, textvariable=var, values=values, width=14))
            widget.grid(row=1, column=i, sticky="ew", padx=(0, 8))
            self.editors.append(widget)
        self.add_btn = ttk.Button(edit, text="加入舊片", command=self.add)
        self.add_btn.grid(row=1, column=4)
        ttk.Button(edit, text="清除輸入", command=self.clear_editor).grid(row=1, column=5, padx=(5, 0))
        ttk.Separator(body).grid(row=6, column=0, sticky="ew", pady=8)
        bottom = line(7)
        self.save_btn = ttk.Button(bottom, text="發布至共用資料夾", command=self.save)
        self.save_btn.pack(side="right")
        ttk.Label(bottom, textvariable=self.status, foreground="#085b75", wraplength=540).pack(side="left")
        ttk.Label(body, text="僅顯示最近三筆，較早資料一併保留。未讀到資料不代表無舊片。此處不會寫入 RIS。",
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
            failure="同步失敗。請確認連線與權限，重新載入以核對發布狀態。"):
        # Never do network filesystem I/O in the event loop. Lock inputs while
        # in flight so that late responses cannot appear under another case.
        self.busy = True
        self.status.set(message)
        states = []
        def freeze(widget):
            if isinstance(widget, tk.Toplevel):
                return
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
        if any(w and w.win.winfo_exists() and w.busy.active for w in
               (self.reviews, self.imports, self.progress)):
            self.status.set("請等查詢或發布完成再關閉。")
            return
        if self.reviews and self.reviews.win.winfo_exists() and not self.reviews.discard():
            return
        if self.discard():
            self.root.destroy()

    def totals_busy(self):
        return bool(self.progress and self.progress.win.winfo_exists() and self.progress.busy.active)

    def leave_folder(self):
        """Before the folder changes: edits discarded and the totals window
        (which reads only the folder it was opened with) closed. Not while
        that window is still reading."""
        if self.totals_busy():
            self.status.set("請等進度與月統計讀取完成再更換資料夾。")
            return False
        if not self.discard():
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
            self.status.set(f"NAS 共 {count} 筆。打字員請按「匯入名單查舊片」或「舊片審核」，單筆查閱請輸入資料後載入。")
        self.run(open_folder, ready)

    def disable(self):
        if self.leave_folder():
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
        self.details.set("")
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
            self.details.set("")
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
        self.rows = sorted(result.priors, key=lambda p: p.taken, reverse=True) if result else []
        done = snapshot.completion
        details = [f"{done.assistant}　{done.at.replace('T', ' ')} 完成"] if done else []
        if result and result.masses:
            details.append("腫塊　" + "、".join(sync.SITES[s] for s in result.masses))
        if result and result.operated_sides:
            details.append("手術史　" + "、".join(sync.SIDES[s] for s in result.operated_sides))
        if result and result.mastectomy:
            details.append("全乳切除　" + "、".join(sync.SIDES[s] for s in result.mastectomy))
        self.details.set("\n".join(details))
        self.state.set(sync.STATES[result.state] if result else sync.STATES["first"])
        self.status.set(f"已載入第 {snapshot.revision} 版，請核對。" if result else "尚無同步紀錄。")
        self.render()

    def render(self):
        self.tree.delete(*self.tree.get_children())
        for i, row in enumerate(self.rows[:3]):
            self.tree.insert("", "end", iid=str(i), values=(row.taken, row.label))
        self.state_box.configure(state="readonly" if self.base else "disabled")
        self.remove_btn.configure(state="normal" if self.rows else "disabled")
        self.save_btn.configure(state="normal" if self.base and self.dirty else "disabled")
        for i, widget in enumerate(self.editors):
            widget.configure(state=("readonly" if i else "normal") if self.base else "disabled")
        self.add_btn.configure(state="normal" if self.base else "disabled")

    def pending(self):
        return bool(self.taken.get()) or self.grade.get() != sync.EXTERNAL

    def clear_editor(self):
        self.taken.set("")
        self.grade.set(sync.EXTERNAL)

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
        raise ValueError("請選擇查詢結果。")

    def add(self):
        try:
            row = sync.Prior.from_label(sync.day(self.taken.get().strip()), self.grade.get())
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
                self.state.set(sync.STATES["first"])
            self.change_state()

    def save(self):
        if self.pending():
            self.status.set("尚有未加入的舊片，請先按「加入舊片」。")
            return
        base, folder = self.base, self.folder
        try:
            previous = base.result or sync.Result("first")
            result = replace(previous, state=self.key(sync.STATES, self.state), priors=tuple(self.rows))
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

    # ------------------------------------------- worklist -> PACS -> local review

    def track(self):
        if not self.folder:
            self.status.set("請先選擇 NAS 共用資料夾。")
            return
        if self.progress and self.progress.win.winfo_exists():
            self.progress.win.lift()
            if self.progress.busy.active:
                return
            self.progress.folder = self.folder
            self.progress.reload()
            return
        self.progress = ProgressWindow(self.root, self.folder)

    def batch(self):
        """Import window: worklist -> PACS -> local review store (nothing shared)."""
        if self.imports is not None and self.imports.win.winfo_exists():
            self.imports.win.lift()
            return
        self.imports = review_window.ImportWindow(self.root, self.review)

    def review(self):
        """Review window: check each case, then publish it to the shared folder."""
        if self.reviews is not None and self.reviews.win.winfo_exists():
            self.reviews.win.lift()
            self.reviews.reload()
            return
        self.reviews = review_window.ReviewWindow(self.root, lambda: self.folder)


def main():
    root = tk.Tk()
    PriorWindow(root)
    root.mainloop()
