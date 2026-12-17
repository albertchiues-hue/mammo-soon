"""Preview a RIS worklist export before the PACS batch (assistant PC).

Every order in the export is listed with its row number, order name, modality
and order code. Orders whose name contains a keyword, or whose order code is
listed, are preselected; the assistant confirms the selection before any PACS
query. Nothing here touches PACS, RIS or the shared folder. Patient IDs and
accessions never appear in exception messages.
"""
from __future__ import annotations

import json
import os
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path

from . import prior_batch as batch
from . import prior_sync as sync
from .prior_batch import Row

DEFAULT_KEYWORDS = ("乳", "篩", "巡迴", "mammography")
EXCLUDED_NAMES = ("spot", "compression", "magnification")
BAD_RULES = "本機篩選規則無法讀取，已改用預設關鍵字。"
ORDER_NAME = "醫囑名稱"
FALLBACK_NAMES = ("檢查名稱", "檢查項目", "Study Description")
MODALITY = ("檢查別", "Modality")
ORDER_CODE = ("醫令代碼",)
DATE_CONFLICT = "同一檢單有不同檢查日，請先更正"
MAX_PATIENTS = 300   # PacsBatch limit per run


@dataclass(frozen=True)
class Rules:
    keywords: tuple[str, ...] = DEFAULT_KEYWORDS
    codes: tuple[str, ...] = ()


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).casefold()


def parse_lines(text: str) -> tuple[str, ...]:
    """One rule per line; blank lines dropped, order kept, repeats removed."""
    return tuple(dict.fromkeys(line.strip() for line in str(text).splitlines() if line.strip()))


def hit(name: str, code: str, rules: Rules, use_name: bool = True, use_code: bool = True) -> str:
    """Why this order is preselected, or "" when no rule matches."""
    reasons = []
    if use_name:
        folded = _fold(name)
        for keyword in rules.keywords:
            if keyword.strip() and _fold(keyword.strip()) in folded:
                reasons.append(f"名稱含「{keyword}」")
                break
    if use_code and str(code).strip() and str(code).strip() in (c.strip() for c in rules.codes):
        reasons.append("醫令代碼相符")
    return "；".join(reasons)


def rules_path() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "MammoSoonRisBridge" / "worklist-rules.json"


def load_rules(path: Path | None = None) -> tuple[Rules, str]:
    """Saved rules and a notice; the defaults when missing or unreadable."""
    try:
        raw = json.loads((path or rules_path()).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Rules(), ""
    except (OSError, ValueError):
        return Rules(), BAD_RULES
    if (not isinstance(raw, dict)
            or not all(isinstance(raw.get(k), list) for k in ("keywords", "codes"))
            or not all(isinstance(v, str) for k in ("keywords", "codes") for v in raw[k])):
        return Rules(), BAD_RULES
    return Rules(parse_lines("\n".join(raw["keywords"])), parse_lines("\n".join(raw["codes"]))), ""


def save_rules(rules: Rules, path: Path | None = None) -> None:
    target = path or rules_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"keywords": list(rules.keywords), "codes": list(rules.codes)}, ensure_ascii=False)
    sync._publish(target, data.encode("utf-8"), replace=True)


# ---------------------------------------------------------------- sheet -> preview


@dataclass(frozen=True)
class Entry:
    """One order (merged duplicates) or one invalid row, as listed in the preview."""
    line: int                 # row number as Excel shows it
    row: Row | None           # None exactly when `error` is set
    name: str
    modality: str
    code: str
    error: str = ""
    conflict: str = ""
    hit: str = ""
    excluded: str = ""

    @property
    def selectable(self) -> bool:
        return self.row is not None and not self.excluded

    @property
    def key(self) -> tuple[str, str]:
        return (self.row.pid, self.row.acc) if self.row else ("#", str(self.line))


@dataclass(frozen=True)
class Preview:
    entries: tuple[Entry, ...]   # Excel row order
    name_header: str             # header actually used for names; "" when unusable
    use_name: bool
    use_code: bool
    notices: tuple[str, ...] = ()


def _columns(header: list, names) -> list[int]:
    wanted = {batch._norm(n) for n in names}
    return [i for i, value in enumerate(header) if batch._norm(value) in wanted]


def _text(cells, col: int | None) -> str:
    if col is None or col >= len(cells):
        return ""
    value = cells[col].value
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _invalid(cells, pc: int, ac: int, dc: int) -> tuple[str, Row | None]:
    import xlrd

    if max(pc, ac, dc) >= len(cells):
        return "缺少欄位", None
    if cells[pc].ctype != xlrd.XL_CELL_TEXT or cells[ac].ctype != xlrd.XL_CELL_TEXT:
        return "病歷號或檢單號不是文字格式（可能遺失前導零）", None
    pid, acc = str(cells[pc].value).strip(), str(cells[ac].value).strip()
    if not batch.PATIENT_ID.match(pid) or not pid.strip("0"):
        return "病歷號格式不符", None
    if not batch.ACCESSION.match(acc):
        return "檢單號格式不符", None
    exam = batch._exam_day(cells[dc].value) if cells[dc].ctype == xlrd.XL_CELL_TEXT else None
    if not exam:
        return "檢查日無法辨識", None
    return "", Row(pid, acc, exam)


def _parse(sheet) -> Preview:
    lookup = {batch._norm(n): k for k, names in batch.HEADERS.items() for n in names}
    header = cols = None
    for r in range(min(20, sheet.nrows)):
        found: dict[str, list[int]] = {}
        for c, value in enumerate(sheet.row_values(r)):
            key = lookup.get(batch._norm(value))
            if key:
                found.setdefault(key, []).append(c)
        if len(found) == 3:
            header, cols = r, found
            break
    if header is None or any(len(v) != 1 for v in cols.values()):
        raise ValueError("名單需有唯一的病歷號、檢單號、檢查日欄位。")
    pc, ac, dc = cols["pid"][0], cols["acc"][0], cols["date"][0]
    titles = sheet.row_values(header)
    names = _columns(titles, (ORDER_NAME,)) or _columns(titles, FALLBACK_NAMES)
    name_col = names[0] if len(names) == 1 else None
    modalities = _columns(titles, MODALITY)
    codes = _columns(titles, ORDER_CODE)
    code_col = codes[0] if len(codes) == 1 else None
    keys = _columns(titles, ("Study Key",))
    header_name = str(titles[name_col]).strip() if name_col is not None else ""
    name_label = header_name or ORDER_NAME

    entries: list[Entry] = []
    first: dict[tuple[str, str], int] = {}       # key -> index in entries
    repeats: dict[int, list[int]] = {}           # index -> repeated row numbers
    differs: dict[int, list[str]] = {}           # index -> differing field labels
    for r in range(header + 1, sheet.nrows):
        cells = sheet.row(r)
        if not any(str(cell.value).strip() for cell in cells):
            continue
        line = r + 1
        name = _text(cells, name_col)
        modality = _text(cells, modalities[0] if len(modalities) == 1 else None)
        code = _text(cells, code_col)
        error, row = _invalid(cells, pc, ac, dc)
        if row is None:
            entries.append(Entry(line, None, name, modality, code, error=error))
            continue
        row = replace(row, study_key=batch.study_key_of(cells, keys))
        # Check every source row before merging orders, including later duplicates.
        folded = _fold(name)
        keyword = next((word for word in EXCLUDED_NAMES if word in folded), "")
        excluded = f"排除：第 {line} 列名稱含「{keyword}」" if keyword else ""
        index = first.get((row.pid, row.acc))
        if index is None:
            first[row.pid, row.acc] = len(entries)
            entries.append(Entry(line, row, name, modality, code, excluded=excluded))
            continue
        kept = entries[index]
        if kept.row is None:          # already a date conflict
            continue
        repeats.setdefault(index, []).append(line)
        if kept.row.exam != row.exam:
            entries[index] = replace(kept, row=None, error=DATE_CONFLICT)
            continue
        if excluded and not kept.excluded:
            entries[index] = replace(kept, excluded=excluded)
        labels = differs.setdefault(index, [])
        for label, mine, theirs in ((name_label, kept.name, name),
                                    ("檢查別", kept.modality, modality),
                                    ("醫令代碼", kept.code, code)):
            if mine != theirs and label not in labels:
                labels.append(label)
    for index, labels in differs.items():
        kept = entries[index]
        if labels and kept.selectable:
            lines = "、".join(str(n) for n in (kept.line, *repeats[index]))
            entries[index] = replace(kept, conflict=f"第 {lines} 列重複，{'、'.join(labels)}不同")
    return Preview(tuple(entries), header_name, name_col is not None, code_col is not None)


def apply_rules(preview: Preview, rules: Rules) -> Preview:
    """Recompute rule hits and notices; the file is not read again."""
    use_name = preview.use_name and bool(rules.keywords)
    entries = tuple(replace(e, hit="" if not e.selectable or e.conflict else
                            hit(e.name, e.code, rules, use_name, preview.use_code))
                    for e in preview.entries)
    notices = []
    if preview.use_name and batch._norm(preview.name_header) != batch._norm(ORDER_NAME):
        notices.append(f"未找到「{ORDER_NAME}」，改用「{preview.name_header}」比對。")
    if not preview.use_name:
        notices.append("醫囑名稱欄缺少或重複，名稱關鍵字預選已停用。")
    elif not rules.keywords:
        notices.append("未設定名稱關鍵字，名稱預選已停用。")
    if rules.codes and not preview.use_code:
        notices.append("醫令代碼欄缺少或重複，代碼預選已停用。")
    conflicts = sum(bool(e.conflict) for e in entries)
    if conflicts:
        notices.append(f"{conflicts} 張檢單重複出現且分類不同，未自動勾選，請人工判斷。")
    dates = sum(e.error == DATE_CONFLICT for e in entries)
    if dates:
        notices.append(f"{dates} 張檢單有不同檢查日，不可匯入，請先更正 RIS 名單。")
    return replace(preview, entries=entries, notices=tuple(notices))


def preview_sheet(sheet, rules: Rules) -> Preview:
    return apply_rules(_parse(sheet), rules)


def read_preview(path: Path, rules: Rules) -> Preview:
    return batch.read_sheet(path, lambda sheet: preview_sheet(sheet, rules))


# ---------------------------------------------------------------- selection

VIEWS = ("全部", "已勾選", "未勾選")


def display_order(entries) -> list[Entry]:
    """Same names together, names by first appearance, Excel order within a name, blank names last."""
    entries = list(entries)
    rank: dict[str, int] = {}
    for e in entries:
        folded = _fold(e.name).strip()
        if folded:
            rank.setdefault(folded, len(rank))
    last = len(rank)
    return sorted(entries, key=lambda e: (rank.get(_fold(e.name).strip(), last), e.line))


class Selection:
    """The assistant's checks. Manual decisions survive view changes and rematching."""

    def __init__(self, preview: Preview):
        self.preview = preview
        self.manual: dict[tuple[str, str], bool] = {}

    def checked(self, entry: Entry) -> bool:
        if not entry.selectable:
            return False
        return self.manual.get(entry.key, bool(entry.hit))

    def toggle(self, entry: Entry) -> None:
        if entry.selectable:
            self.manual[entry.key] = not self.checked(entry)

    def rematch(self, rules: Rules) -> None:
        self.preview = apply_rules(self.preview, rules)

    def visible(self, view: str) -> list[Entry]:
        wanted = {"已勾選": True, "未勾選": False}.get(view)
        return [e for e in display_order(self.preview.entries)
                if wanted is None or self.checked(e) == wanted]

    def counts(self) -> tuple[int, int, int]:
        rows = self.chosen()
        valid = sum(e.selectable for e in self.preview.entries)
        return len(rows), len({r.pid for r in rows}), valid - len(rows)

    def chosen(self) -> list[Row]:
        return [e.row for e in self.preview.entries if self.checked(e)]
