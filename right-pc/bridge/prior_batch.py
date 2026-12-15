"""Batch prior lookup: RIS worklist XLS -> G3PACS (PacsBatch.exe) -> prior-sync folder.

Patient IDs and accessions go to PacsBatch.exe on stdin and never appear on a
command line, on screen or in a log. Reports are read and graded inside
PacsBatch.exe (tools/ris-probe/BiRads.cs); only the BI-RADS category comes back.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import prior_sync as sync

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


def worklist(path: Path) -> list[Row]:
    """Mammo worklist rows (病歷號, 檢單號, 檢查日) in list order.

    Numeric ID cells (leading zeros may be lost), malformed values and repeated
    (病歷號, 檢單號) pairs are skipped. Raises ValueError with a fixed message.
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
        return rows_from_sheet(book.sheet_by_index(0))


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
    rows, seen = [], set()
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
            continue
        seen.add((pid, acc))
        rows.append(Row(pid, acc, exam))
    if not rows:
        raise ValueError("名單中沒有可用的病歷號／檢單號／檢查日。")
    return rows


def patients(rows: list[Row]) -> list[tuple[str, str]]:
    """One (pid, earliest exam day) per patient, in first-seen order."""
    order, earliest = [], {}
    for row in rows:
        if row.pid not in earliest:
            order.append(row.pid)
            earliest[row.pid] = row.exam
        else:
            earliest[row.pid] = min(earliest[row.pid], row.exam)
    return [(pid, earliest[pid]) for pid in order]


# ---------------------------------------------------------------- protocol


@dataclass
class Outcome:
    state: str = ""                       # "", "found"/"none" when done, "failed"
    priors: list[tuple[str, str, str]] = field(default_factory=list)  # (YYYYMMDD, report, grade)
    reason: str = ""                      # failure code and counts from PacsBatch.exe (no IDs)


def stdin_lines(people: list[tuple[str, str]]) -> str:
    return "".join(f"CASE {i} {pid} {exam}\n" for i, (pid, exam) in enumerate(people)) + "END\n"


def parse(line: str, outcomes: list[Outcome]) -> str | None:
    """Apply one PacsBatch.exe output line. Returns a short progress text or None.

    Lines: CASE <i> start | CASE <i> failed <code> | CASE <i> done <n>
           PRIOR <i> <YYYYMMDD> reported <category or -> | PRIOR <i> <YYYYMMDD> unread
    """
    parts = line.split()
    if len(parts) < 3 or parts[0] not in ("CASE", "PRIOR") or not parts[1].isdigit():
        return None
    i = int(parts[1])
    if i >= len(outcomes):
        return None
    out = outcomes[i]
    if parts[0] == "CASE":
        if parts[2] == "start":
            return f"正在查詢第 {i + 1}/{len(outcomes)} 位…"
        if parts[2] == "failed":
            out.state, out.priors, out.reason = "failed", [], " ".join(parts[3:])
        elif parts[2] == "done":
            out.state = "found" if out.priors else "none"
        return None
    if len(parts) < 4:
        return None
    taken, kind = parts[2], parts[3]
    if kind == "reported" and len(parts) == 5:
        grade = parts[4] if parts[4] in sync.GRADES else ""
        out.priors.append((taken, "reported", grade))
    else:
        out.priors.append((taken, "unknown", ""))
    return None


# ---------------------------------------------------------------- publish


@dataclass
class Tally:
    found: int = 0
    none: int = 0
    failed: int = 0
    kept: int = 0      # already had a result: left untouched
    errors: int = 0
    graded: int = 0


def publish_all(folder: Path, rows: list[Row], people: list[tuple[str, str]],
                outcomes: list[Outcome]) -> Tally:
    """Write one result per worklist row. Existing results are never overwritten."""
    tally = Tally()
    index = {pid: i for i, (pid, _) in enumerate(people)}
    for row in rows:
        out = outcomes[index[row.pid]]
        if not out.state:
            continue  # never reached (batch stopped)
        try:
            case = sync.Case.identify(row.pid, row.acc, row.exam)
            priors = []
            for taken, report, grade in out.priors:
                day = sync.day(taken)
                if day < case.exam:
                    priors.append(sync.Prior(day, "unknown", report, grade))
            priors.sort(key=lambda p: p.taken, reverse=True)
            state = "failed" if out.state == "failed" else ("found" if priors else "none")
            result = sync.Result(state, tuple(priors))
            base = sync.read(folder, case)
            # Keep any real result (manual or earlier batch). Only an earlier
            # "query failed" may be replaced, and never by another failure.
            if base.result is not None and (base.result.state != "failed" or state == "failed"):
                tally.kept += 1
                continue
            sync.publish(folder, base, result)
        except (ValueError, OSError):
            tally.errors += 1
            continue
        setattr(tally, state, getattr(tally, state) + 1)
        tally.graded += sum(1 for p in priors if p.grade)
    return tally


# ---------------------------------------------------------------- PacsBatch.exe


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


def exe_path() -> Path:
    return _root() / "build" / "ris-probe" / "PacsBatch.exe"


def g3_area() -> int:
    """The one visible G3PACS MDI query area (window handle)."""
    import sys
    tools = str(_root() / "tools" / "ris-probe")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from pacs_probe import g3_window_classes
    areas: list[int] = []
    g3_window_classes(areas)
    if len(areas) != 1:
        raise ValueError("請開啟 G3PACS 查詢畫面（只開一個、不要縮小），並將一組查詢欄位選為「病例號」。")
    return areas[0]


def start(people: list[tuple[str, str]]):
    """Start PacsBatch.exe, hand over the cases on stdin, return (process, first line)."""
    import subprocess
    exe = exe_path()
    if not exe.is_file():
        raise ValueError("找不到 PacsBatch.exe，請先執行 tools\\ris-probe\\Build-Batch.ps1。")
    area = g3_area()
    proc = subprocess.Popen([str(exe), str(area)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        proc.stdin.write(stdin_lines(people))
        proc.stdin.flush()
        first = proc.stdout.readline().strip()
    except OSError:
        proc.kill()
        raise ValueError("PACS 工具通訊中斷。") from None
    if not first.startswith("READY"):
        proc.kill()
        reason = first if first.startswith(("STOP", "CANCELLED")) else "沒有回應"
        raise ValueError(f"PACS 畫面核對未通過（{reason}）。請確認查詢畫面在最前面，且只有一組欄位選為「病例號」。")
    return proc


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
    try:
        proc.stdin.write("RUN\n")
        proc.stdin.close()
        for raw in proc.stdout:
            line = raw.strip()
            if line.startswith("STOP") and not run.stop:
                run.stop = line
            else:
                text = parse(line, run.outcomes)
                if text:
                    progress(text)
        proc.wait()
    except OSError:
        run.stop = run.stop or "STOP pipe"
    return run
