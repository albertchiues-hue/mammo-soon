"""Typist screen: import a RIS worklist, review each case, publish it to the NAS.

Import: RIS worklist XLS -> preview (checked orders only) -> G3PACS
(PacsBatch.exe) -> local review store.
Review: the typist checks each case (prior dates, BI-RADS, masses, surgery and
mastectomy sides), then presses Enter to publish it to the shared folder and
move to the next. Nothing reaches the shared folder from the import step.
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import exam_day
from . import prior_theme as theme
from . import prior_batch as batch
from . import prior_images
from . import prior_review as review
from . import handoff_store
from . import prior_sync as sync
from . import worklist_preview as preview
from .preview_window import PreviewWindow

FONT = theme.FONT
NO_FOLDER = "請先按上方「選擇資料夾…」設定 NAS 共用資料夾。"


# Rows a person has to look into first. They are never chosen by themselves and cannot be published.
DAY_MOVED, NAS_ERROR = "日期衝突", "NAS 異常"


def describe_moved(record: review.Record, moved: exam_day.Moved) -> str:
    """What to do about an order with another exam day in the shared folder, and what is stored there."""
    lines = [f"本次匯入的檢查日期：{record.exam}", f"共用資料夾的檢查日期：{moved.exam}", ""]
    if not moved.final:
        return "\n".join(lines + [
            "尚無以原日期發布的紀錄。請核對 RIS 的檢查日期後，重新匯入這張檢單；詢問是否更新日期時確認，即可繼續審核。"])
    lines += ["已有以原日期發布的紀錄。原紀錄保持不變，不能以新日期發布。請核對 RIS 的檢查日期：",
              f"・應為 {moved.exam}：請更正 RIS 後重新匯入，即可繼續使用原紀錄。",
              f"・應為 {record.exam}：需要人工處理，請通知負責醫師。原完成紀錄不會自動沿用到新日期。", ""]
    snap = moved.snapshot
    if snap is None or snap.result is None:
        return "\n".join(lines + ["原紀錄：備稿或判讀進度，沒有舊片完成紀錄。"])
    done, result = snap.completion, snap.result
    lines.append(f"原紀錄（唯讀，NAS 第 {snap.revision} 版）："
                 + (f"{done.assistant}　{done.at.replace('T', ' ')} 完成" if done else "未署名"))
    lines.append("　" + sync.STATES[result.state])
    lines += [f"　{p.taken}　{p.label}" for p in result.priors]
    for title, values, labels in (("腫塊", result.masses, sync.SITES), ("手術史", result.operated_sides, sync.SIDES),
                                  ("全乳切除", result.mastectomy, sync.SIDES)):
        if values:
            lines.append(f"　{title}：" + "、".join(labels[v] for v in values))
    return "\n".join(lines)


class Busy:
    """One task at a time for a window: run `fn` off the Tk thread, then call
    `done(value)` or `fail(message)` on it.

    While it runs, inputs under `win` are disabled (other Toplevels keep their
    own Busy), so a late answer can never land under another case. The window
    itself stays movable and keeps showing progress.
    """

    FROZEN = (ttk.Entry, ttk.Button, ttk.Checkbutton, ttk.Treeview)

    def __init__(self, win: tk.Misc):
        self.win = win
        self.active = False

    def run(self, fn, done, fail, failure="操作失敗。", progress=None):
        if self.active:
            return
        self.active = True
        frozen = []

        def freeze(widget):
            if isinstance(widget, tk.Toplevel) and widget is not self.win:
                return
            if isinstance(widget, self.FROZEN):
                frozen.append((widget, widget.state(["disabled"])))
            elif isinstance(widget, tk.Checkbutton):
                frozen.append((widget, widget.cget("state")))
                widget.configure(state="disabled")
            for child in widget.winfo_children():
                freeze(child)

        freeze(self.win)
        q: Queue = Queue()

        def worker():
            try:
                q.put((True, fn()))
            except ValueError as e:
                q.put((False, str(e)))
            except Exception:
                q.put((False, failure))

        def poll():
            if progress:
                progress()
            try:
                ok, value = q.get_nowait()
            except Empty:
                self.win.after(100, poll)
                return
            for widget, state in frozen:
                if not widget.winfo_exists():
                    continue
                if isinstance(widget, tk.Checkbutton):
                    widget.configure(state=state)
                else:
                    widget.state(state)
            self.active = False
            (done if ok else fail)(value)

        threading.Thread(target=worker, daemon=True).start()
        self.win.after(100, poll)


class ReviewWindow:
    """Import + review in one frame, packed into `master`."""

    COLS = ("檢查日", "病歷號", "檢查單號", "狀態", "打字員", "完成時間")
    PCOLS = ("舊片日期", "檢查結果")
    # Set by the window around this one: a shared folder is wanted but could not be
    # opened. Without a folder the assistant switched sharing off on purpose.
    folder_failed = False

    def __init__(self, master: tk.Misc, shared_folder, busy: Busy | None = None):
        self.win = ttk.Frame(master, style="Page.TFrame")
        self.win.pack(fill="both", expand=True)
        self.top = self.win.winfo_toplevel()
        self.shared_folder = shared_folder
        self.busy = busy or Busy(self.top)
        self.preview_window = None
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
        self.import_status = tk.StringVar(
            value="G3PACS 停在查詢畫面，選好「病例號」及「儀器」兩個查詢欄位後，匯入 RIS 匯出的名單（.xls），"
                  "在預覽勾選要查詢的乳攝檢單。結果先存本機，逐筆確認後才傳至 NAS。")

        body = self.win
        body.columnconfigure(0, weight=0)   # the case list keeps its width;
        body.columnconfigure(1, weight=1)   # extra room goes to the editor
        body.rowconfigure(2, weight=1)
        imports = ttk.Frame(body, padding=(10, 2))
        imports.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self.import_btn = ttk.Button(imports, text="匯入名單查舊片…", command=self.start, style="Import.TButton")
        self.import_btn.pack(side="left")
        ttk.Label(imports, textvariable=self.import_status, wraplength=820, justify="left").pack(
            side="left", padx=10)
        top = ttk.Frame(body, padding=(10, 2))
        top.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(top, text="舊片審核", style="Title.TLabel").pack(side="left")
        ttk.Label(top, textvariable=self.counts, style="Count.TLabel").pack(side="left", padx=16)
        ttk.Button(top, text="重新整理", command=self.reload).pack(side="right")
        self.who = ttk.Combobox(top, textvariable=self.assistant, state="readonly",
                                values=sync.ASSISTANTS, width=9)
        self.who.pack(side="right", padx=(4, 14))
        self.who.bind("<<ComboboxSelected>>", self.remember)
        ttk.Label(top, text="目前打字員").pack(side="right")
        self.filter = ttk.Combobox(top, textvariable=self.view, width=10, state="readonly",
                                    values=("全部", "待處理", "已完成", DAY_MOVED, *sync.ASSISTANTS))
        self.filter.pack(side="left")
        self.filter.bind("<<ComboboxSelected>>", self.filter_changed)
        self.last_filter = self.view.get()

        left = ttk.Frame(body, style="Card.TFrame", padding=7)
        left.grid(row=2, column=0, sticky="nsew", padx=(0, 8))
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        # 完成時間 stays in the row values (sorting) but shows only on the right.
        self.cases = ttk.Treeview(left, columns=self.COLS, displaycolumns=self.COLS[:5],
                                  show="headings", selectmode="browse", height=11)
        for i, w in enumerate((84, 64, 134, 62, 60)):
            self.cases.heading(self.COLS[i], text=self.COLS[i], command=lambda i=i: self.sort(i))
            self.cases.column(self.COLS[i], width=w, anchor="center", minwidth=56, stretch=False)
        self.cases.tag_configure("done", **theme.DONE)
        self.cases.tag_configure("warn", **theme.WARN)
        self.cases.grid(row=0, column=0, sticky="nsew")
        sc = ttk.Scrollbar(left, command=self.cases.yview)
        sc.grid(row=0, column=1, sticky="ns")
        self.cases.configure(yscrollcommand=sc.set)
        self.cases.bind("<<TreeviewSelect>>", self.pick)
        ttk.Label(left, text="點欄名排序　｜　綠色已完成，橘色請核對", style="Hint.TLabel").grid(
            row=1, column=0, sticky="w", pady=5)
        history = ttk.Frame(left)
        history.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        for col in (1, 2):
            history.columnconfigure(col, weight=1, uniform="side")
        for row, (key, caption, variables, color) in enumerate((
                ("surgery", "手術史", self.surgery, theme.GREEN),
                ("mastectomy", "全乳切除", self.mastectomy, theme.AMBER))):
            ttk.Label(history, text=caption, font=(FONT, 13, "bold"), foreground=color).grid(
                row=row, column=0, sticky="w", padx=(2, 14))
            for col, (side, var) in enumerate(variables.items(), start=1):
                button = tk.Checkbutton(
                    history, variable=var, indicatoron=False, font=(FONT, 13, "bold"),
                    anchor="center", cursor="hand2", padx=10, pady=7, borderwidth=1,
                    background=theme.PAGE, selectcolor=color, relief="flat", offrelief="flat",
                    command=lambda k=key: self.history_changed(k))
                button.grid(row=row, column=col, sticky="ew", padx=4, pady=3)
                self.history_buttons[key, side] = button
        ttk.Label(history, text="依本次影像預選，可手動更改。部分切除只勾手術史。", style="Hint.TLabel").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(history, textvariable=self.history_note, wraplength=400,
                  foreground=theme.AMBER, font=(FONT, 10, "bold")).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

        right = ttk.Frame(body, style="Card.TFrame", padding=(9, 5))
        right.grid(row=2, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(6, weight=1)
        ttk.Label(right, textvariable=self.header, font=(FONT, 11, "bold"), wraplength=540).grid(
            row=0, column=0, sticky="w")
        bar = ttk.Frame(right)
        bar.grid(row=1, column=0, sticky="ew", pady=2)
        self.state_box = ttk.Combobox(bar, textvariable=self.state, state="readonly", width=11)
        self.state_box.pack(side="left")
        self.state_box.bind("<<ComboboxSelected>>", self.change_state)
        ttk.Label(bar, textvariable=self.history).pack(side="left", padx=8)
        ttk.Label(bar, textvariable=self.warning, foreground=theme.AMBER, wraplength=330).pack(side="right")

        self.priors = ttk.Treeview(right, columns=self.PCOLS, show="headings", selectmode="browse", height=3)
        for c in self.PCOLS:
            self.priors.heading(c, text=c)
            self.priors.column(c, width=100, anchor="center")
        self.priors.grid(row=2, column=0, sticky="ew")
        self.priors.bind("<<TreeviewSelect>>", self.pick_prior)
        edit = ttk.Frame(right)
        edit.grid(row=3, column=0, sticky="ew", pady=2)
        ttk.Label(edit, text="選取列結果").grid(row=0, column=0)
        self.result_box = ttk.Combobox(edit, textvariable=self.grade, values=sync.CHOICES,
                                       state="readonly", width=14)
        self.result_box.grid(row=0, column=1, padx=8)
        self.result_box.bind("<<ComboboxSelected>>", self.apply)
        self.remove_btn = ttk.Button(edit, text="移除選取列", command=self.remove)
        self.remove_btn.grid(row=0, column=2)
        add = ttk.Frame(right)
        add.grid(row=4, column=0, sticky="ew", pady=2)
        ttk.Label(add, text="補登日期 YYYYMMDD").pack(side="left")
        self.date_entry = ttk.Entry(add, textvariable=self.taken, width=12)
        self.date_entry.pack(side="left", padx=6)
        self.manual_box = ttk.Combobox(add, textvariable=self.manual, values=review.MANUAL,
                                       state="readonly", width=11)
        self.manual_box.pack(side="left")
        ttk.Button(add, text="加入舊片", command=self.add).pack(side="left", padx=6)
        sites = ttk.LabelFrame(right, text="腫塊位置　可複選", padding=1)
        sites.grid(row=5, column=0, sticky="ew", pady=2)
        self.map = tk.Canvas(sites, width=428, height=148, background=theme.BASE,
                             highlightthickness=0, cursor="hand2")
        self.map.pack(anchor="center")
        self.map.bind("<Button-1>", self.toggle_site)
        imp = ttk.LabelFrame(right, padding=2)
        imp.grid(row=6, column=0, sticky="nsew")
        self.review_notice = tk.StringVar()
        caption = ttk.Frame(imp)
        imp.configure(labelwidget=caption)
        ttk.Label(caption, text="PACS Impression（唯讀）", style="TLabelframe.Label").pack(side="left")
        ttk.Label(caption, textvariable=self.review_notice, foreground=theme.AMBER,
                  font=(FONT, 10, "bold")).pack(side="left", padx=8)
        self.text = tk.Text(imp, height=4, width=45, wrap="word", font=("Consolas", 10),
                            state="disabled", **theme.TEXT)
        scroll = ttk.Scrollbar(imp, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(fill="both", expand=True)
        bottom = ttk.Frame(body, padding=(8, 2))
        bottom.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(bottom, textvariable=self.status, foreground=theme.DEEP, wraplength=610).pack(side="left")
        self.publish_btn = ttk.Button(bottom, text="完成並傳至 NAS　Enter →", command=self.publish,
                                      style="Primary.TButton")
        self.publish_btn.pack(side="right")
        ttk.Button(bottom, text="刪除本機這筆", command=self.drop, style="Delete.TButton").pack(side="right", padx=8)
        self.enter_case = None
        # Enter publishes only while focus is inside this frame, never from the
        # preview or progress window: give every widget here its own bind tag.
        keys = f"ReviewKeys{id(self)}"
        for key in ("Return", "KP_Enter"):
            self.win.bind_class(keys, f"<KeyPress-{key}>", self.enter)
            self.win.bind_class(keys, f"<KeyRelease-{key}>", self.release)
        def tag(widget):
            tags = list(widget.bindtags())
            tags.insert(2, keys)
            widget.bindtags(tags)
            for child in widget.winfo_children():
                tag(child)
        tag(self.win)
        self.reload()

    # -------------------------------- worklist -> preview -> PACS -> local store

    def start(self):
        if self.busy.active:
            return
        if self.preview_window is not None and self.preview_window.win.winfo_exists():
            self.preview_window.show()
            return
        if not self.discard():
            return
        path = filedialog.askopenfilename(parent=self.top, title="選取 RIS 匯出的名單",
                                          filetypes=[("Excel 97–2003", "*.xls")])
        if not path:
            return
        self.import_btn.configure(state="disabled")
        self.import_status.set("正在讀取名單…")

        def load():
            rules, notice = preview.load_rules()
            return rules, notice, preview.read_preview(Path(path), rules)

        self.busy.run(load, self.show_preview, self.import_failed,
                      failure="無法讀取名單。請使用 RIS 直接匯出的 XLS。")

    def import_failed(self, message):
        self.import_btn.configure(state="normal")
        self.import_status.set(message)

    def show_preview(self, value):
        rules, notice, pv = value
        self.import_status.set("請在預覽視窗勾選要查詢的檢單，按「確認匯入」後才會查 PACS。")
        self.preview_window = PreviewWindow(self.top, pv, rules, notice, self.query,
                                            lambda: self.import_failed("已取消，PACS 未動作，名單未匯入。"))

    def query(self, rows):
        """Only the checked orders reach PACS and the local review store."""
        self.import_status.set("正在核對 PACS 畫面…")

        def prepare():
            people = batch.patients(rows)
            if len(people) > preview.MAX_PATIENTS:
                raise ValueError(f"一次最多查詢 {preview.MAX_PATIENTS} 位病人，請分批匯出。")
            return rows, people, batch.start(people, rows)

        self.busy.run(prepare, self.ready, self.back_to_preview,
                      failure="無法啟動 PACS 查詢。請確認名單與 G3PACS 查詢畫面。")

    def back_to_preview(self, message):
        """PACS never started: show the hidden preview again with the assistant's checks."""
        self.import_failed(message)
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
                "結果只存在本機，逐筆確認後才傳至 NAS。"
                + ("\n目前這筆未傳送的修改將會放棄。" if self.has_edits() else "") + "\n\n開始？"),
                default="cancel", parent=self.top):
            batch.cancel(proc)
            self.back_to_preview("已取消，PACS 未動作。可在預覽調整勾選後再確認匯入。")
            return
        if self.preview_window is not None:
            self.preview_window.done()
            self.preview_window = None
        progress: Queue = Queue()
        self.import_status.set("正在查詢 PACS 舊片，請勿操作 G3PACS。")
        self.show(None)   # nothing to edit (or publish) while the list is rewritten

        def go():
            run = batch.execute(proc, people, progress.put)
            counts = review.save_batch(rows, people, run.outcomes, batch.why)
            # The day's index is still published right after the batch query;
            # a failure is reported to the assistant instead of ignored.
            day, conflicts = date.today().isoformat(), []
            if not self.folder and self.folder_failed:
                list_warning = handoff_store.LIST_NOT_CONNECTED
            else:
                list_warning = handoff_store.publish_day_list(self.folder, rows, day, conflicts=conflicts)
            index = {pid: i for i, (pid, _) in enumerate(people)}
            results = [run.outcomes[index[r.pid]].sides(r) for r in rows
                       if run.outcomes[index[r.pid]].state]
            return run, counts, results, list_warning, (self.folder, rows, day, conflicts)

        def poll_progress():
            try:
                while True:
                    self.import_status.set(progress.get_nowait())
            except Empty:
                pass

        def interrupted(message):
            self.import_btn.configure(state="normal")
            self.reload(force=True)
            self.import_status.set(message)

        self.busy.run(go, self.finished, interrupted, progress=poll_progress,
                      failure="查詢中斷，本機只保存了已完成的部分，請核對清單。")

    def finished(self, value):
        run, counts, results, list_warning, (folder, rows, day, conflicts) = value
        summary = (f"本次匯入：有舊片 {counts['found']}、查無舊片 {counts['none']}、"
                   f"查詢失敗 {counts['failed']}（以名單筆數計）。")
        matched = sum(1 for image, _ in results if image and not image.unknown)
        sides = [f"本次影像側別已辨識 {matched} / {len(results)} 筆。"]
        for code, n in Counter(error or "UNKNOWN" for image, error in results if not image or image.unknown).items():
            reason = prior_images.ERRORS.get(code, "有影像側別不明")
            sides.append(f"{reason} {n} 筆，請人工核對。")
        problems = [f"　查詢失敗 {n} 位：{label}" for label, n in batch.reasons(run.outcomes).items()]
        if counts["errors"]:
            problems.append(f"{counts['errors']} 筆無法儲存，請核對。")
        if run.stop:
            problems.append(f"批次提前停止：{run.stop}")
        self.import_btn.configure(state="normal")
        confirmed = self.confirm_exams([c for c in conflicts if not c.locked])
        declined = [c for c in conflicts if c not in confirmed]
        list_warning = list_warning or handoff_store.exam_warning(declined)
        if not confirmed:
            self.reload(force=True)
        self.import_status.set(summary + "".join(sides) + "請逐筆核對，按 Enter 傳至 NAS。")
        if list_warning:
            self.import_status.set(self.import_status.get() + "\n" + list_warning.splitlines()[0])
            problems.append(list_warning)
        if problems:
            messagebox.showwarning("請核對匯入結果", "\n".join([summary, *problems]), parent=self.top)
        if confirmed:
            self.update_exams(folder, rows, day, confirmed, declined)

    EXAMS_PER_PAGE = 10

    def confirm_exams(self, conflicts):
        """Nobody else can tell which exam day is right, so the assistant decides. Returns the ones to
        change: only what was shown in a question that was answered with yes."""
        confirmed, size = [], self.EXAMS_PER_PAGE
        pages = [conflicts[i:i + size] for i in range(0, len(conflicts), size)]
        for number, page in enumerate(pages, 1):
            part = f"（第 {number} / {len(pages)} 頁，共 {len(conflicts)} 筆）" if len(pages) > 1 else ""
            if messagebox.askyesno("檢查日期與 NAS 名單不同", (
                    f"下列檢單已在 NAS 名單內，檢查日期與本次匯入不同{part}：\n\n"
                    + "\n".join(f"{c.pid}　{c.acc}　{c.listed} → {c.imported}" for c in page)
                    + f"\n\n是否將這 {len(page)} 筆在 NAS 名單的日期更新為本次匯入的日期？順序和批次不變。"),
                    default="no", parent=self.top):
                confirmed += page
        return confirmed

    def update_exams(self, folder, rows, day, confirmed, declined):
        """A new version of the index with the confirmed exam days; the old version stays."""
        before = self.import_status.get()

        def publish():
            left = []
            warning = handoff_store.publish_day_list(folder, rows, day, confirmed=confirmed, conflicts=left)
            return warning, left

        def done(value):
            warning, left = value
            # Somebody else changed these meanwhile: what was confirmed is not what the index says now
            new = [c for c in left if c not in declined]
            again = self.confirm_exams([c for c in new if not c.locked])
            refused = [c for c in new if c not in again]
            warning = warning or handoff_store.exam_warning(refused)
            open_keys = {(c.pid, c.acc) for c in left}
            changed = 0 if warning and not left else sum((c.pid, c.acc) not in open_keys for c in confirmed)
            if not again:
                self.reload(force=True)
            said = [f"NAS 當日名單已更新 {changed} 筆檢查日期。"] if changed else []
            self.import_status.set("\n".join([before, *said, *warning.splitlines()[:1]]))
            if warning:
                messagebox.showwarning("請核對匯入結果", warning, parent=self.top)
            if again:
                self.update_exams(folder, rows, day, again, declined + refused)

        self.busy.run(publish, done,
                      lambda message: done((handoff_store.LIST_PUBLISH_FAILED + "\n原因：" + message, [])))

    # ------------------------------------------------------------------ review

    def remember(self, event=None):
        try:
            sync.remember(self.assistant.get())
        except OSError:
            self.status.set("無法記住打字員，下次開啟請重新選擇。")

    def discard(self):
        return not self.busy.active and (not self.has_edits() or
            messagebox.askyesno("放棄修改", "目前這筆尚未發布，確定放棄修改？", parent=self.top))

    def has_edits(self):
        return bool(self.dirty or self.taken.get().strip())

    def close(self):
        if self.discard():
            self.win.destroy()

    def reload(self, force=False):
        if self.busy.active or not (force or self.discard()):
            return
        review.purge()
        self.records = review.load_all()
        self.image_conflicts = {key for key, n in Counter(r.study_key for r in self.records).items()
                                if key and n > 1}
        self.counts.set("")
        self.folder = self.shared_folder()
        self.snapshots, self.errors, self.moved = {}, set(), {}
        self.cases.delete(*self.cases.get_children())
        self.show(None)
        if not self.folder:
            self.status.set(NO_FOLDER)
            return
        folder = self.folder
        cases = [r.case for r in self.records]
        self.status.set("正在核對 NAS 完成紀錄…")

        def load():
            snapshots, errors = sync.scan(folder, cases)
            moved = exam_day.moved(folder, cases, snapshots)
            # The records of these are fine, only made for another exam day
            return snapshots, errors - moved.keys(), moved

        def loaded(data):
            self.snapshots, self.errors, self.moved = data
            self.redraw()
            self.cases.focus_set()
            said = []
            if self.moved:
                said.append(f"{len(self.moved)} 筆檢查日期與 NAS 不同，需要人工處理：請點選標示「{DAY_MOVED}」的列查看。")
            if self.errors:
                said.append("部分 NAS 紀錄無法核對，橘色異常列無法發布，請確認後重新整理。")
            self.status.set("".join(said) or "請核對資料，按 Enter 儲存並前往下一筆。")

        self.busy.run(load, loaded, self.status.set, failure="無法連線 NAS，請重新整理。")

    def row(self, i):
        r = self.records[i]
        snap = self.snapshots.get(r.case.key)
        done = snap and snap.completion
        if done:
            label, tag = "已完成", "done"
        elif r.case.key in self.moved:
            label, tag = DAY_MOVED, "warn"
        elif r.case.key in self.errors:
            label, tag = NAS_ERROR, "warn"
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
        self.counts.set(f"待處理 {len(rows)-done-len(self.errors)-len(self.moved)}　已完成 {done}　異常 {len(self.errors)}"
                        + (f"　{DAY_MOVED} {len(self.moved)}" if self.moved else ""))
        if self.sort_col is not None:
            rows.sort(key=lambda x: x[1][self.sort_col], reverse=self.descending)
        self.cases.delete(*self.cases.get_children())
        visible, pending = [], []
        view = self.view.get()
        for iid, values, tag in rows:
            if view not in ("全部", values[3], values[4], "已完成" if tag == "done" else "待處理"):
                continue
            self.cases.insert("", "end", iid=iid, tags=(tag,), values=values)
            visible.append(iid)
            if tag != "done" and values[3] not in (NAS_ERROR, DAY_MOVED):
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
        moved = None
        if iid is not None:
            original = self.records[int(iid)]
            moved = self.moved.get(original.case.key)
            if moved:
                self.header.set(f"{original.pid}　{original.acc}　檢查日期待人工核對")
            elif original.case.key in self.errors:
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
                    done = snap.completion
                    self.warning.set(f"{done.assistant}　{done.at[5:16].replace('T', ' ')} 完成"
                                     f"　｜　NAS 第 {snap.revision} 版")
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
        if moved:
            self.set_text(describe_moved(original, moved), DAY_MOVED)

    def history_changed(self, key):
        if not self.current:
            return
        if key == "mastectomy":
            note = self.history_note.get().split("　預選")[0]
            if "已手動調整" not in note:
                self.history_note.set(note + "　已手動調整")
        self.modified()
        self.render_history()

    def render_history(self):
        for (key, side), button in self.history_buttons.items():
            selected = getattr(self, key)[side].get()
            fg = "white" if selected else theme.INK
            button.configure(text=("☑  " if selected else "☐  ") + sync.SIDES[side],
                             state="normal" if self.current else "disabled",
                             foreground=fg, activeforeground=fg,
                             activebackground=button.cget("selectcolor") if selected else theme.SOFT)

    def draw_sites(self):
        canvas = self.map
        canvas.delete("all")
        for side, cx, title, tx in (("R", 120, "右", 24), ("L", 308, "左", 404)):
            canvas.create_text(tx, 74, text=title, tags="side", fill=theme.INK, font=(FONT, 15, "bold"))
            # Facing the patient, the outer quadrants lie at the two screen edges.
            codes = ("UI", "UO", "LO", "LI") if side == "R" else ("UO", "UI", "LI", "LO")
            for i, code in enumerate((*codes, "C")):
                key = side + code
                selected = self.masses[key].get()
                colors = dict(fill=theme.DEEP if selected else theme.SOFT, outline="#94A3B8", width=2)
                if code == "C":
                    canvas.create_oval(cx-21, 53, cx+21, 95, tags=key, **colors)
                    x, y = cx, 74
                else:
                    canvas.create_arc(cx-70, 4, cx+70, 144, start=i*90, extent=90, tags=key, **colors)
                    x, y = cx + (31 if i in (0, 3) else -31), 74 + (-31 if i < 2 else 31)
                canvas.create_text(x, y, text=sync.SITES[key][2:], tags=key,
                                   font=(FONT, 10, "bold"), fill="white" if selected else theme.INK)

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
                "刪除此筆", "從本機刪除這筆審核資料？（不影響 NAS）", parent=self.top):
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
                "確定更新 NAS？首次完成的打字員和時間將保留。", default="no", parent=self.top):
            return
        order = list(self.cases.get_children())
        position = order.index(self.index)
        following = order[position+1:] + order[:position]
        self.status.set("正在發布至 NAS…")

        def done(snapshot):
            self.snapshots[snapshot.case.key] = snapshot
            self.redraw(after=following)
            self.cases.focus_set()
            self.status.set(f"{rec.pid} 已發布第 {snapshot.revision} 版。" +
                            ("已選下一筆。" if self.current else "目前清單沒有其他可處理的個案。"))

        self.busy.run(lambda: review.publish(rec, folder, overwrite=True, assistant=name, expected=base),
                      done, self.status.set, failure="發布失敗。請確認 NAS 連線與權限，重新整理核對。")
