"""Read-only diagnostics for a RIS-exported Excel 97–2003 worklist."""
import io
import re
import unicodedata
from pathlib import Path

import xlrd

MAX_BYTES = 16 * 1024 * 1024
FIELDS = {
    "病歷號": ("病歷號", "病歷號碼", "病歷編號", "Patient ID", "MRN"),
    "檢查單號": ("檢單號", "檢查單號", "檢查單號碼", "Accession Number", "Accession No", "Acc No"),
    "檢查日期": ("檢查日", "檢查日期", "檢查時間", "檢查日期時間", "Study Date"),
    "檢查名稱": ("檢查名稱", "檢查項目", "Study Description"),
    "檢查別": ("檢查別", "Modality"),
    "醫令代碼": ("醫令代碼",),
}


def normalize(value):
    return re.sub(r"[\s_.-]", "", unicodedata.normalize("NFKC", str(value))).casefold()


def find_header(sheet):
    lookup = {normalize(name): field for field, names in FIELDS.items() for name in names}
    for row in range(min(20, sheet.nrows)):
        columns = {}
        for index, value in enumerate(sheet.row_values(row)):
            field = lookup.get(normalize(value))
            if field:
                columns.setdefault(field, []).append(index)
        if len(columns) >= 2 and ("病歷號" in columns or "檢查單號" in columns):
            return row, columns
    return None, {}


def summarize_sheet(sheet):
    header, columns = find_header(sheet)
    if header is None:
        return "無法辨識 RIS 欄名，請確認是否為待報告清單。"
    selected = {field: indices[0] for field, indices in columns.items() if len(indices) == 1}
    missing = dict.fromkeys(selected, 0)
    total = numeric = 0
    for row in range(header + 1, sheet.nrows):
        cells = sheet.row(row)
        if not any(str(cell.value).strip() for cell in cells):
            continue
        total += 1
        for field, index in selected.items():
            cell = cells[index] if index < len(cells) else None
            if cell is None or cell.ctype == xlrd.XL_CELL_ERROR or not str(cell.value).strip():
                missing[field] += 1
            elif field in ("病歷號", "檢查單號") and cell.ctype != xlrd.XL_CELL_TEXT:
                numeric += 1

    lines = [f"XLS 名單　標題下方有 {total} 筆非空白列，共 {sheet.ncols} 欄。", ""]
    for field in FIELDS:
        if field not in columns:
            status = "未辨識到欄位"
        elif field not in selected:
            status = "有多個候選欄位，請核對"
        else:
            status = f"第 {selected[field] + 1} 欄，空白或錯誤 {missing[field]} 筆"
        lines.append(f"{field}　{status}")
    if numeric:
        lines.append("識別碼含非文字格式，請核對前導零和位數。")
    lines.append("\n只檢查欄位及缺值，未核對個案或篩選乳攝。")
    return "\n".join(lines)


def inspect_xls(path):
    try:
        with Path(path).open("rb") as source:
            data = source.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return "名單超過 16 MB，請縮小匯出範圍。"
        with xlrd.open_workbook(file_contents=data, logfile=io.StringIO(),
                                on_demand=True, ragged_rows=True) as book:
            if book.nsheets != 1:
                return "請選用只有一張工作表的 RIS 匯出檔，避免混用名單。"
            return summarize_sheet(book.sheet_by_index(0))
    except OSError:
        return "無法讀取檔案，請確認檔案位置和讀取權限。"
    except Exception:
        # xlrd errors can contain cell values or workbook metadata.
        return "無法辨識檔案，請使用 RIS 直接匯出的未加密 XLS。"



PATIENT_ID = re.compile(r"\A[0-9]{4,16}\Z")
ACCESSION = re.compile(r"\A\S{5,64}\Z")


def _text(value):
    # xlrd reads numeric cells as float; whole numbers become their digits.
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def candidates(sheet, limit=2):
    """First `limit` distinct (病歷號, 檢查單號) pairs in worklist order.

    Rows with a malformed ID or a short accession are skipped. Raises
    ValueError if either column is missing or ambiguous. Never logs values.
    """
    header, columns = find_header(sheet)
    if header is None or len(columns.get("病歷號", [])) != 1 or len(columns.get("檢查單號", [])) != 1:
        raise ValueError("columns")
    pid_col, acc_col = columns["病歷號"][0], columns["檢查單號"][0]
    found, seen = [], set()
    for row in range(header + 1, sheet.nrows):
        cells = sheet.row(row)
        if max(pid_col, acc_col) >= len(cells):
            continue
        # A numeric cell may have lost leading zeros (0291880 -> 291880.0): skip it.
        if cells[pid_col].ctype != xlrd.XL_CELL_TEXT or cells[acc_col].ctype != xlrd.XL_CELL_TEXT:
            continue
        pid, acc = _text(cells[pid_col].value), _text(cells[acc_col].value)
        if not PATIENT_ID.match(pid) or not pid.strip("0") or not ACCESSION.match(acc) or pid in seen:
            continue
        seen.add(pid)
        found.append((pid, acc))
        if len(found) == limit:
            break
    return found
