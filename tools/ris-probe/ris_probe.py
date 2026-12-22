"""Standalone local diagnostic. No RIS edits, automatic clicks or raw logging."""
import queue
import re
import sys
import threading
import unicodedata
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "right-pc"))

from bridge.mammo_ris_inject import _request
import ris_staging_probe

TABLE = re.compile(r"rows=([0-9]{1,9}),cols=([0-9]{1,5}),selRow=(-?[0-9]{1,9})")
WINDOW = re.compile(r"(F[0-9]+(?:/W[0-9]+)*)/JRootPane\[[0-9]+\]/")
MARKER = re.compile(r"(?<![a-z])bi[\s‐‑–—-]*rads?(?![a-z])", re.I)
HISTORY = "/ViewHistoryReportDialog$PatientBasicPanel["
AREA = re.compile(r"/JScrollPane\[[01]\]/JViewport\[0\]/PohaiTextArea\[0\]$")


def window(path):
    match = WINDOW.match(path)
    return match[1] if match else None


def history_areas(components):
    # A dialog has a sibling patient panel and two text areas. Never use the
    # current Exam, a field in another window, or a best-guess editor.
    roots = {window(c["path"]) for c in components if HISTORY in c["path"]}
    if not roots:
        return [], "未偵測到舊報告視窗。請從右側開啟一份舊報告。"
    if len(roots) != 1 or None in roots:
        return [], "無法唯一辨識舊報告，請只保留一個舊報告視窗。"
    root = roots.pop()
    areas = [c for c in components if window(c["path"]) == root
             and c.get("isTextInput") is True and c.get("editable") is False
             and AREA.search(c["path"])]
    if not areas or len(areas) > 2:
        return [], "找到舊報告視窗，文字欄配置尚未確認。"
    return areas, ""


def summarize(components, scan=False):
    lines = []
    worklist = False
    export_panels = set()
    panel = "/ReportWorkListPanel[0]/"
    for c in components:
        if (panel in c["path"] and c.get("class", "").endswith("Button")
                and not c.get("isTextInput")
                and re.search(r"匯出|export|excel|csv", c.get("text") or "", re.I)):
            export_panels.add(c["path"].split(panel)[0])
    for c in components:
        if c.get("isTextInput") is not False:
            continue
        m = TABLE.fullmatch(c.get("text") or "")
        if not m:
            continue
        rows, cols, selected = map(int, m.groups())
        is_worklist = panel in c["path"] and c["path"].endswith("/ReportWorkListPanel$2[0]")
        name = "可見表格"
        if is_worklist:
            name = "RIS 待報告清單"
            worklist = True
        elif c["path"].endswith("/ReportMainPanel$2[0]"):
            name = "右側歷史表格"
        selection = "未選取" if selected < 0 else f"選取第 {selected + 1} 列"
        lines.append(f"{name}　{rows} 列 × {cols} 欄　{selection}")
        if is_worklist and c["path"].split(panel)[0] in export_panels:
            lines.append("清單面板有匯出相關按鈕。未執行匯出，格式與欄位待確認。")
    if lines:
        lines.append("橋接只提供表格結構，尚未讀取每列的欄位值。")
    else:
        lines.append("未辨識到可見表格。請讓 RIS 清單保持顯示。")
    areas, reason = history_areas(components)
    lines.append("")
    if worklist and not any(HISTORY in c["path"] for c in components):
        lines.append("如需檢查舊報告，請進入個案並開啟右側舊報告視窗。")
    elif reason:
        lines.append(reason)
    elif not any(int(c["textLen"]) > 0 for c in areas):
        lines.append("舊報告文字欄為空，請等內容載入後重試。")
    elif not scan:
        lines.append("舊報告有非空白文字欄。尚未檢查內文。")
    else:
        texts = [c["text"] for c in areas if int(c["textLen"]) > 0]
        if not all(isinstance(t, str) and t.strip() and
                   not re.fullmatch(r"<(?:len|digits):[0-9]+>", t) for t in texts):
            lines.append("舊報告內容空白或被遮蔽，無法驗證。")
        elif any(MARKER.search(unicodedata.normalize("NFKC", t)) for t in texts):
            lines.append("可讀取舊報告內文，找到 BI-RADS 字樣。")
        else:
            lines.append("可讀取舊報告內文，未找到 BI-RADS 字樣。")
        lines.append("只檢查字樣，未判定分級或確認是否為乳攝檢查。")
    return "\n".join(lines)


def diagnose(scan=False):
    # Only return strings constructed from fixed messages and structural numbers.
    # Even a masked inspect reply can include sensitive labels and titles.
    try:
        ping = _request("ping")
        if ping.get("ok") is not True:
            return "RIS 橋接未就緒，請確認已開啟 RIS。"
        version = int(ping["agentVersion"])
        reply = _request("inspect", mask=True)
        if reply.get("ok") is not True:
            return "無法取得畫面結構，請等 RIS 載入完成後重試。"
        if scan:
            areas, reason = history_areas(reply["components"])
            if not areas:
                return reason
            if any(int(c["textLen"]) > 0 for c in areas):
                reply = _request("inspect", mask=False)
                if reply.get("ok") is not True:
                    return "橋接未能提供舊報告內容。"
        return f"已連線　RIS Bridge v{version}\n\n" + summarize(reply["components"], scan)
    except (FileNotFoundError, ConnectionError, TimeoutError, OSError):
        return "無法連線。請確認這台電腦已安裝 RIS 橋接，並在同一帳號下開啟 RIS。"
    except Exception:
        # Never expose response contents or exception text in the UI.
        return "無法解析橋接回覆，請確認版本與目前畫面。"


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from worklist_xls import inspect_xls
    from pacs_probe import inspect_pacs, inspect_columns

    root = tk.Tk()
    root.title("Mammo Soon  |  RIS 唯讀檢測")
    root.minsize(610, 410)
    panel = ttk.Frame(root, padding=22)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="RIS 名單、舊報告與 PACS", font=("Microsoft JhengHei UI", 16, "bold")).pack(anchor="w")
    ttk.Label(panel, text="可直接選取 XLS，或先開啟 RIS 或 PACS 畫面，再選擇對應檢查。").pack(anchor="w", pady=(6, 16))
    controls = ttk.Frame(panel)
    controls.pack(fill="x")
    results = queue.Queue()

    def finish():
        try:
            summary = results.get_nowait()
        except queue.Empty:
            root.after(100, finish)
            return
        show(summary)
        for button in buttons:
            button.configure(state="normal")

    def run(scan):
        if scan and not messagebox.askokcancel(
            "僅限已授權的資料",
            "橋接會將目前可見欄位原文傳到本機記憶體。\n"
            "只在舊報告視窗內檢查 BI-RADS 字樣，不顯示或儲存原文及分級。\n\n"
            "請確認已開啟正確的舊報告，檢查期間不要切換畫面。是否繼續？",
            default="cancel", parent=root):
            return
        start_check("正在檢查本機 RIS…", lambda: diagnose(scan))

    def check_columns():
        if messagebox.askokcancel(
                "PACS 欄位檢查",
                "請確認清單僅含已授權的個案，並在檢查期間保持畫面不變。\n"
                "將在本機讀取前 100 列的儀器、檢查日期、檢查描述及檢查名稱。\n"
                "只顯示統計，不會輸入資料或送出查詢。是否繼續？",
                default="cancel", parent=root):
            start_check("正在檢查 PACS 欄位…", inspect_columns)

    def check_report():
        if messagebox.askokcancel(
                "PACS 下方報告檢查",
                "請只選取一筆已授權的檢查，等下方報告顯示完成後再繼續。\n"
                "會在本機讀取下方的文字並檢查 BI-RADS 字樣，不顯示或儲存原文。\n"
                "檢查期間請勿切換個案。是否繼續？",
                default="cancel", parent=root):
            start_check("正在檢查 PACS 下方文字…", lambda: inspect_columns(report=True))

    def choose_xls():
        path = filedialog.askopenfilename(parent=root, title="選取 RIS 匯出的 XLS 名單",
                                          filetypes=[("Excel 97–2003", "*.xls")])
        if path:
            start_check("正在本機檢查 XLS 名單…", lambda: inspect_xls(path))

    def start_check(message, check):
        for button in buttons:
            button.configure(state="disabled")
        show(message)
        threading.Thread(target=lambda: results.put(check()), daemon=True).start()
        root.after(100, finish)

    buttons = [ttk.Button(controls, text="檢查 XLS 名單", command=choose_xls),
               ttk.Button(controls, text="RIS 畫面結構", command=lambda: run(False)),
               ttk.Button(controls, text="舊報告 BI-RADS 字樣", command=lambda: run(True)),
               ttk.Button(controls, text="PACS 清單結構",
                          command=lambda: start_check("正在檢查 G3PACS 清單…", inspect_pacs)),
               ttk.Button(controls, text="PACS 欄位檢查", command=check_columns),
               ttk.Button(controls, text="PACS 下方報告", command=check_report),
               ttk.Button(controls, text="RIS 暫存結構",
                          command=lambda: start_check("正在檢查 RIS 暫存結構…", ris_staging_probe.live_summary))]
    for i, button in enumerate(buttons):
        button.grid(row=i // 3, column=i % 3, sticky="ew", padx=(0, 10), pady=3, ipadx=5, ipady=4)
    box = ttk.Frame(panel)
    box.pack(fill="both", expand=True, pady=(16, 12))
    output = tk.Text(box, wrap="char", font=("Microsoft JhengHei UI", 11), height=16,
                     width=58, padx=12, pady=12, relief="flat", spacing3=4)
    scroll = ttk.Scrollbar(box, command=output.yview)
    output.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    output.pack(fill="both", expand=True)

    def show(message):
        output.configure(state="normal")
        output.delete("1.0", "end")
        output.insert("1.0", message)
        output.configure(state="disabled")

    show("選擇上方的檢查方式。檢查 XLS 不需開啟 RIS，只顯示統計。")
    ttk.Label(panel, text="僅在本機分析。不修改檔案、不寫入報告、不儲存結果。").pack(anchor="w")
    root.mainloop()


if __name__ == "__main__":
    main()
