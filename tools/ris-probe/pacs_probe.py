"""G3PACS structure check and separately requested column statistics."""
from collections import Counter
import ctypes as ct
from ctypes import wintypes as wt
from pathlib import Path, PureWindowsPath
import subprocess
import sys


def g3_window_classes(targets=None):
    user = ct.WinDLL("user32")
    kernel = ct.WinDLL("kernel32")
    callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def bind(fn, result, *args):
        fn.restype = result
        fn.argtypes = args
        return fn

    dword_ptr = ct.POINTER(wt.DWORD)
    visible = bind(user.IsWindowVisible, wt.BOOL, wt.HWND)
    minimized = bind(user.IsIconic, wt.BOOL, wt.HWND)
    owner = bind(user.GetWindowThreadProcessId, wt.DWORD, wt.HWND, dword_ptr)
    get_class = bind(user.GetClassNameW, ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
    enumerate_windows = bind(user.EnumWindows, wt.BOOL, callback, wt.LPARAM)
    children = bind(user.EnumChildWindows, wt.BOOL, wt.HWND, callback, wt.LPARAM)
    open_process = bind(kernel.OpenProcess, wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    image_name = bind(kernel.QueryFullProcessImageNameW, wt.BOOL, wt.HANDLE,
                      wt.DWORD, wt.LPWSTR, dword_ptr)
    close = bind(kernel.CloseHandle, wt.BOOL, wt.HANDLE)
    owners = {}

    def is_g3(hwnd):
        pid = wt.DWORD()
        if not owner(hwnd, ct.byref(pid)):
            return False
        if pid.value not in owners:
            owners[pid.value] = False
            handle = open_process(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                try:
                    path = ct.create_unicode_buffer(32768)
                    length = wt.DWORD(len(path))
                    if image_name(handle, 0, path, ct.byref(length)):
                        owners[pid.value] = PureWindowsPath(path.value).name.casefold() == "g3pacs.exe"
                finally:
                    close(handle)
        return owners[pid.value]

    # Query counts only. Never request item text or pass pointers into PACS.
    send = bind(user.SendMessageTimeoutW, ct.c_ssize_t, wt.HWND, wt.UINT,
                wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ct.POINTER(ct.c_size_t))
    parent = bind(user.GetParent, wt.HWND, wt.HWND)
    LVM_GETITEMCOUNT, HDM_GETITEMCOUNT = 0x1004, 0x1200

    def count(hwnd, message):
        value = ct.c_size_t()
        if send(hwnd, message, 0, 0, 0x0002, 100, ct.byref(value)) and value.value <= 0x7fffffff:
            return value.value
        return None

    result = []
    clients = set()
    lists = {}
    headers = {}

    @callback
    def child(hwnd, unused):
        if visible(hwnd) and is_g3(hwnd):
            name = ct.create_unicode_buffer(256)
            if get_class(hwnd, name, len(name)):
                kind = name.value.casefold()
                result[-1].append(kind)
                if kind == "mdiclient":
                    clients.add(hwnd)
                elif kind == "syslistview32":
                    lists[hwnd] = count(hwnd, LVM_GETITEMCOUNT)
                elif kind == "sysheader32":
                    headers[parent(hwnd)] = count(hwnd, HDM_GETITEMCOUNT)
        return True

    @callback
    def top(hwnd, unused):
        if visible(hwnd) and not minimized(hwnd) and is_g3(hwnd):
            result.append([])
            children(hwnd, child, 0)
        return True

    if not enumerate_windows(top, 0):
        raise OSError()
    if targets is not None:
        # Hand over the visible MDI client that holds the query screens. G3PACS also
        # shows viewer/toolbar top-level windows, so the top window is not unique.
        # The reader finds the active screen, worklist and fields by structure.
        targets.extend(sorted(clients))
    return result, [(rows, headers.get(hwnd)) for hwnd, rows in lists.items()]


def summarize_pacs(windows, sizes):
    if not windows:
        return "未辨識到可見的 G3PACS 視窗。請開啟查詢清單並確認視窗未最小化。"
    counts = Counter(name for group in windows for name in group)
    grids = sum(n for name, n in counts.items() if "grid" in name)
    groups = [
        ("文字輸入框", counts["edit"]), ("下拉選單", counts["combobox"]),
        ("日期選擇器", counts["sysdatetimepick32"]), ("按鈕", counts["button"]),
        ("標準清單", counts["syslistview32"]), ("清單標題列", counts["sysheader32"]),
        ("樹狀清單", counts["systreeview32"]), ("類別名稱含 Grid", grids),
    ]
    lines = [f"G3PACS　{len(windows)} 個可見視窗，{sum(counts.values())} 個子元件。", ""]
    lines.extend(f"{label}　{count}" for label, count in groups)
    if sizes:
        lines.append("")
        for i, (rows, cols) in enumerate(sizes, 1):
            r = "未知" if rows is None else rows
            c = "未知" if cols is None else cols
            lines.append(f"清單 {i}　{r} 列 × {c} 欄")
    lines.append("\n只檢查結構。未知代表無法取得數量，並非空清單。")
    return "\n".join(lines)


def inspect_pacs():
    try:
        return summarize_pacs(*g3_window_classes())
    except Exception:
        return "無法檢查 G3PACS 視窗結構。請確認在 Windows 報告電腦上執行。"



def summarize_columns(output):
    rows, devices, dates, descriptions, names, codes, parsed = map(int, output.split())
    limit = min(rows, 100)
    if (rows < 1 or not 0 <= codes <= devices <= limit or not 0 <= parsed <= dates <= limit
            or not 0 <= descriptions <= limit or not 0 <= names <= limit):
        raise ValueError()
    return (
        f"G3PACS 清單共 {rows} 列，檢查前 {limit} 列。\n\n"
        f"儀器　{devices} 筆有值，{codes} 筆為 2–5 個英文字母\n"
        f"檢查日期　{dates} 筆有值，{parsed} 筆可解析日期\n"
        f"檢查描述　{descriptions} 筆有值\n"
        f"檢查名稱　{names} 筆有值\n\n"
        "未核對身分或篩選乳攝。筆數僅代表當前清單，可能受查詢條件限制。"
    )


def summarize_report(output):
    flags = output.split()
    if len(flags) != 2 or any(flag not in (b"0", b"1") for flag in flags):
        raise ValueError()
    kind = "多行" if flags[0] == b"1" else "單行"
    marker = "找到" if flags[1] == b"1" else "未找到"
    return (f"PACS 下方報告區可讀取{kind}文字，兩種讀法去除空白後一致。\n"
            f"{marker} BI-RADS 字樣。\n\n"
            "只確認目前的文字區。未驗證報告是否已隨選取列更新，也未判定分級。")


def inspect_columns(report=False):
    try:
        targets = []
        g3_window_classes(targets)
        if len(targets) != 1:
            return "找不到唯一的 G3PACS 查詢區。請開啟查詢畫面，並保持視窗未最小化。"
        folder = (Path(sys._MEIPASS) if getattr(sys, "frozen", False)
                  else Path(__file__).resolve().parents[2] / "build" / "ris-probe")
        command = [str(folder / "PacsColumns.exe"), str(targets[0])]
        if report:
            command.append("report")
        result = subprocess.run(command,
                                capture_output=True, timeout=12, creationflags=0x08000000)
        if result.returncode == 0:
            return summarize_report(result.stdout) if report else summarize_columns(result.stdout)
        return {
            3: "找不到作用中的 PACS 查詢清單，或清單缺少儀器、檢查日期、檢查描述、檢查名稱欄。",
            4: "目前清單為空，無法驗證欄位內容。",
            5: "檢查期間清單或選取列改變，請待載入完成再試。",
            7: "請只選取一筆檢查，等下方報告載入後再試。",
            8: "無法唯一辨識清單下方的報告區，請檢查畫面配置。",
            9: "兩次讀取的內容不同，請待報告載入完成再試。",
            10: "報告文字區目前空白，無法判斷有無舊報告。",
        }.get(result.returncode, "無法讀取 PACS 清單欄位。")
    except subprocess.TimeoutExpired:
        return "PACS 欄位檢查逾時，未取得結果。"
    except Exception:
        return "無法完成欄位檢查，請確認已安裝 Windows .NET Framework 4.5 以上版本及完整工具。"

