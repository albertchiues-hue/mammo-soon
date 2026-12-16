"""Batch prior lookup: RIS worklist XLS -> G3PACS (PacsBatch.exe) -> prior-sync folder.

Patient IDs and accessions go to PacsBatch.exe on stdin and never appear on a
command line or in a log. Reports are read and graded inside PacsBatch.exe
(tools/ris-probe/BiRads.cs); only the BI-RADS category and a review excerpt
(Impression or last 15 lines) come back. Results go to the local review store (prior_review), not to
the shared folder: the assistant publishes each case after checking it.
"""
from __future__ import annotations

import base64
import hashlib
import io
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypeVar

from . import prior_sync as sync
from . import prior_images

T = TypeVar("T")

MAX_BYTES = 16 * 1024 * 1024
PATIENT_ID = re.compile(r"\A[0-9]{4,16}\Z")
ACCESSION = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._/-]{4,63}\Z")

HEADERS = {
    "pid": ("病歷號", "病歷號碼", "病歷編號", "patientid", "mrn"),
    "acc": ("檢單號", "檢查單號", "檢查單號碼", "accessionnumber", "accessionno", "accno"),
    "date": ("檢查日", "檢查日期", "檢查時間", "檢查日期時間", "studydate"),
}


# ---------------------------------------------------------------- worklist


@dataclass(frozen=True)
class Row:
    pid: str
    acc: str
    exam: str  # YYYYMMDD
    study_key: str = ""


def _norm(value) -> str:
    import unicodedata
    return re.sub(r"[\s_.-]", "", unicodedata.normalize("NFKC", str(value))).casefold()


def _exam_day(value) -> str | None:
    m = re.match(r"\A\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(value))
    if m:
        y, mo, d = m.groups()
        text = f"{y}{int(mo):02}{int(d):02}"
    else:
        text = str(value).strip()[:8]
    try:
        sync.day(text)
    except ValueError:
        return None
    return text


def read_sheet(path: Path, parse: Callable[[Any], T]) -> T:
    """Open a RIS-exported single-sheet XLS and return `parse(sheet)`.

    Raises ValueError with a fixed message (xlrd errors can contain cell values).
    """
    import xlrd

    with Path(path).open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("名單超過 16 MB，請縮小匯出範圍。")
    try:
        book = xlrd.open_workbook(file_contents=data, logfile=io.StringIO(),
                                  on_demand=True, ragged_rows=True)
    except Exception:
        # xlrd errors can contain cell values.
        raise ValueError("無法辨識檔案，請使用 RIS 直接匯出的未加密 XLS。") from None
    with book:
        if book.nsheets != 1:
            raise ValueError("請選用只有一張工作表的 RIS 匯出檔。")
        return parse(book.sheet_by_index(0))


def worklist(path: Path) -> list[Row]:
    """Mammo worklist rows (病歷號, 檢單號, 檢查日) in list order.

    Numeric ID cells (leading zeros may be lost), malformed values and repeated
    (病歷號, 檢單號) pairs are skipped. Raises ValueError with a fixed message.
    """
    return read_sheet(path, rows_from_sheet)


def study_key_of(cells, keys: list[int]) -> str:
    """The Study Key cell when there is exactly one such column and it holds a number."""
    if len(keys) != 1 or keys[0] >= len(cells):
        return ""
    value = cells[keys[0]].value
    if isinstance(value, float) and value.is_integer() and 0 < value < 10**15:
        value = int(value)
    return str(value).strip() if re.fullmatch("[1-9][0-9]{0,19}", str(value).strip()) else ""


def rows_from_sheet(sheet) -> list[Row]:
    import xlrd

    lookup = {_norm(n): k for k, names in HEADERS.items() for n in names}
    header = cols = None
    for r in range(min(20, sheet.nrows)):
        found = {}
        for c, value in enumerate(sheet.row_values(r)):
            key = lookup.get(_norm(value))
            if key:
                found.setdefault(key, []).append(c)
        if len(found) == 3:
            header, cols = r, found
            break
    if header is None or any(len(v) != 1 for v in cols.values()):
        raise ValueError("名單需有唯一的病歷號、檢單號、檢查日欄位。")
    pc, ac, dc = cols["pid"][0], cols["acc"][0], cols["date"][0]
    keys = [i for i, h in enumerate(sheet.row_values(header)) if _norm(h) == "studykey"]
    rows, seen = [], {}
    for r in range(header + 1, sheet.nrows):
        cells = sheet.row(r)
        if max(pc, ac, dc) >= len(cells):
            continue
        if cells[pc].ctype != xlrd.XL_CELL_TEXT or cells[ac].ctype != xlrd.XL_CELL_TEXT:
            continue
        pid, acc = str(cells[pc].value).strip(), str(cells[ac].value).strip()
        exam = _exam_day(cells[dc].value) if cells[dc].ctype == xlrd.XL_CELL_TEXT else None
        if not PATIENT_ID.match(pid) or not pid.strip("0") or not ACCESSION.match(acc) or not exam:
            continue
        if (pid, acc) in seen:
            if seen[pid, acc] != exam:
                raise ValueError("同一病歷號與檢單號有不同檢查日，請先核對名單。")
            continue
        seen[pid, acc] = exam
        rows.append(Row(pid, acc, exam, study_key_of(cells, keys)))
    if not rows:
        raise ValueError("名單中沒有可用的病歷號／檢單號／檢查日。")
    return rows


def patients(rows: list[Row]) -> list[tuple[str, str]]:
    """Query through the latest exam. save_batch filters each order by its own date."""
    latest = {}
    for row in rows:
        latest[row.pid] = max(latest.get(row.pid, ""), row.exam)
    return list(latest.items())


# ---------------------------------------------------------------- protocol


@dataclass
class Outcome:
    state: str = ""                       # "", "found"/"none" when done, "failed"
    # (YYYYMMDD, report status, BI-RADS, Impression text)
    priors: list[tuple[str, str, str, str]] = field(default_factory=list)
    reason: str = ""                      # failure code and counts from PacsBatch.exe (no IDs)
    studies: dict[tuple[str, str], str] = field(default_factory=dict)

    counts: dict[tuple[str, str], prior_images.Images | None] = field(default_factory=dict)
    missing: dict[tuple[str, str], str] = field(default_factory=dict)

    @staticmethod
    def ref(row: Row):
        return row.exam, hashlib.sha256(row.acc.encode()).hexdigest().upper()

    def study_key(self, row: Row) -> str:
        key = self.studies.get(self.ref(row), "")
        supplied = getattr(row, "study_key", "")
        if key == "conflict" or (supplied and key and key != supplied):
            return "conflict"
        return supplied or key

    def sides(self, row: Row):
        key, ref = self.study_key(row), self.ref(row)
        if self.state not in ("found", "none"):
            return None, "NOT_FOUND"
        if key == "conflict":
            return None, "MISMATCH"
        if ref in self.missing:
            return None, self.missing[ref]
        value = self.counts.get(ref)
        if not value or value.key != key or value.day != row.exam:
            return None, "INVALID" if key else "NO_KEY"
        return value, ""


def stdin_lines(people: list[tuple[str, str]], rows=()) -> str:
    current = {}
    for row in rows:
        suffix = f":{row.study_key}" if row.study_key else ""
        current.setdefault(row.pid, []).append(f" {row.exam}:{row.acc}{suffix}")
    return "".join(f"CASE {i} {pid} {exam}{''.join(current.get(pid, []))}\n"
                   for i, (pid, exam) in enumerate(people)) + "END\n"


def parse(line: str, outcomes: list[Outcome]) -> str | None:
    """Apply one PacsBatch.exe output line. Returns a short progress text or None.

    Lines: CASE <i> start | CASE <i> failed <code> | CASE <i> done <n>
           PRIOR <i> <YYYYMMDD> reported <category or -> <base64 Impression or -> |
           PRIOR <i> <YYYYMMDD> unread
           STUDY <i> <YYYYMMDD> <accession SHA256> <key>
           SIDES <i> <YYYYMMDD> <accession SHA256> <key> <right> <left> <both> <unknown>
           NO_SIDES <i> <YYYYMMDD> <accession SHA256> <reason>
    """
    parts = line.split()
    if len(parts) < 3 or parts[0] not in ("CASE", "PRIOR", "STUDY", "SIDES", "NO_SIDES") or not parts[1].isdigit():
        return None
    i = int(parts[1])
    if i >= len(outcomes):
        return None
    out = outcomes[i]
    if parts[0] in ("STUDY", "SIDES", "NO_SIDES"):
        if (len(parts) < 5 or not re.fullmatch("[0-9]{8}", parts[2])
                or not re.fullmatch("[A-F0-9]{64}", parts[3])):
            return None
        ref = parts[2], parts[3]
        if parts[0] == "NO_SIDES":
            out.missing[ref] = parts[4] if parts[4] in prior_images.ERRORS else "INVALID"
        elif parts[0] == "STUDY" and len(parts) == 5 and re.fullmatch("[1-9][0-9]{0,19}", parts[4]):
            if out.studies.setdefault(ref, parts[4]) != parts[4]:
                out.studies[ref] = "conflict"
        elif parts[0] == "SIDES":
            if (len(parts) != 9 or out.studies.get(ref) != parts[4]
                    or not all(re.fullmatch("[0-9]{1,7}", v) for v in parts[5:])):
                out.missing[ref] = "INVALID"
                return None
            values = [int(n) for n in parts[5:]]
            image = prior_images.Images(parts[4], *values, day=parts[2])
            if not sum(values) or out.counts.setdefault(ref, image) != image:
                out.missing[ref] = "INVALID"
        return None
    if parts[0] == "CASE":
        if parts[2] == "start":
            return f"正在查詢第 {i + 1}/{len(outcomes)} 位…"
        if parts[2] == "failed":
            out.state, out.priors, out.reason = "failed", [], " ".join(parts[3:])
            out.studies.clear()
            out.counts.clear()
            out.missing.clear()
        elif parts[2] == "done":
            if parts[3:] != [str(len(out.priors))]:
                out.state, out.priors, out.reason = "failed", [], "CHECK_count"
            else:
                out.state = "found" if out.priors else "none"
        return None
    if len(parts) < 4:
        return None
    taken, kind = parts[2], parts[3]
    if kind == "reported" and len(parts) == 6:
        grade = parts[4] if parts[4] in sync.GRADES else ""
        impression = ""
        if parts[5] != "-":
            try:
                excerpt = base64.b64decode(parts[5], validate=True).decode("utf-8")
                impression = excerpt[:4000] if grade else "\n".join(excerpt.splitlines()[-15:])
            except (ValueError, UnicodeDecodeError):
                impression = ""
        out.priors.append((taken, "reported", grade, impression))
    else:
        out.priors.append((taken, "unknown", "", ""))
    return None


# ---------------------------------------------------------------- PacsBatch.exe


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


def exe_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "PacsBatch.exe"
    return _root() / "build" / "ris-probe" / "PacsBatch.exe"


def g3_area() -> int:
    """The one visible G3PACS MDI query area (window handle)."""
    if not getattr(sys, "frozen", False):
        tools = str(_root() / "tools" / "ris-probe")
        if tools not in sys.path:
            sys.path.insert(0, tools)
    from pacs_probe import g3_window_classes
    areas: list[int] = []
    g3_window_classes(areas)
    if len(areas) != 1:
        raise ValueError("請開啟 G3PACS 查詢畫面（只開一個、不要縮小），並將一組查詢欄位選為「病例號」。")
    return areas[0]


def start(people: list[tuple[str, str]], rows=()):
    """Start PacsBatch.exe, hand over the cases on stdin, return (process, first line)."""
    import subprocess
    if not 1 <= len(people) <= 300:
        raise ValueError("每次可查詢 1 至 300 位病人，請分批匯出。")
    exe = exe_path()
    if not exe.is_file():
        raise ValueError("找不到 PacsBatch.exe，請先執行 tools\\ris-probe\\Build-Batch.ps1。")
    area = g3_area()
    proc = subprocess.Popen([str(exe), str(area)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        proc.stdin.write(stdin_lines(people, rows))
        proc.stdin.flush()
        first = proc.stdout.readline().strip()
    except OSError:
        proc.kill()
        raise ValueError("PACS 工具通訊中斷。") from None
    if "modality_field=False" in first:
        cancel(proc)
        raise ValueError("請在 G3PACS 查詢畫面另選一組「儀器」欄位，再重新匯入。")
    if not first.startswith("READY"):
        proc.kill()
        reason = first if first.startswith(("STOP", "CANCELLED")) else "沒有回應"
        raise ValueError(f"PACS 畫面核對未通過（{reason}）。請確認查詢畫面在最前面，且只有一組欄位選為「病例號」。")
    return proc, first


def side_check(ready: str, rows: list[Row]) -> str:
    if "site=True" not in ready.split():
        return "此版本未設定院內影像服務，側別需人工核對。"
    missing = sum(not row.study_key for row in rows)
    if "study_column=True" not in ready.split() and missing:
        if "preview=True" in ready.split():
            return "讀完舊片後，程式會選回本次檢查，從預覽自動統計整筆左右張數。"
        return f"本機未偵測到預覽讀取元件，{missing} 筆需人工核對側別。"
    return "將核對本次檢單號及 Study Key，透過院內影像服務自動統計左右張數。"


def cancel(proc) -> None:
    try:
        proc.stdin.write("CANCEL\n")
        proc.stdin.close()
        proc.wait(timeout=10)
    except Exception:
        proc.kill()


def why(reason: str) -> str:
    """Plain-language label for a PacsBatch.exe failure."""
    counts = dict(p.split("=", 1) for p in reason.split() if "=" in p)
    if reason.startswith("CHECK_timeout"):
        rows = counts.get("rows", "")
        if rows == "0":
            return "30 秒內清單一直是 0 筆（PACS 可能沒有這位病人的 MG 影像）"
        if rows.isdigit() and int(rows) > 100:
            return "清單超過 100 筆"
        if counts.get("other_id_rows", "0") != "0":
            return "清單仍顯示其他病人"
        return "清單未穩定"
    if reason.startswith("CHECK_stale_list"):
        return "開始時清單已是這位病人，無法確認是新查詢結果"
    if reason.startswith("LOCATE_MODALITY") or reason.startswith("LOCATE_CLEAR"):
        return "無法設定查詢欄位"
    return "讀取清單或報告時畫面改變"


def reasons(outcomes: list[Outcome]) -> dict[str, int]:
    found: dict[str, int] = {}
    for out in outcomes:
        if out.state == "failed":
            label = why(out.reason)
            found[label] = found.get(label, 0) + 1
    return found


@dataclass
class Run:
    outcomes: list[Outcome]
    stop: str = ""


def execute(proc, people: list[tuple[str, str]], progress=lambda text: None) -> Run:
    """Send RUN and follow PacsBatch.exe to the end."""
    run = Run([Outcome() for _ in people])
    finished = False
    try:
        proc.stdin.write("RUN\n")
        proc.stdin.close()
        for raw in proc.stdout:
            line = raw.strip()
            if line == "DONE":
                finished = True
            elif line.startswith("STOP") and not run.stop:
                run.stop = line
            else:
                text = parse(line, run.outcomes)
                if text:
                    progress(text)
        code = proc.wait()
        if code or not finished or any(not out.state for out in run.outcomes):
            run.stop = run.stop or "工具提前結束，請核對未完成的名單。"
    except OSError:
        run.stop = run.stop or "STOP pipe"
    return run
