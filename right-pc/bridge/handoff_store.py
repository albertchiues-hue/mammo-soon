"""Versioned assistant/physician collaboration records in the shared prior folder.

The prior_sync files stay exactly as they are (hash, exam-day check and the
strict schema 1-4 encoding). Next to them this module keeps:

* ms-draft-<key>-<rev>.json   assistant draft: the exact prior_sync revision it
                              was checked against plus the reference fields
                              (OP site, surgery history, mass location/size,
                              note). Writing it is the last step: a case is
                              "ready" only once this file exists.
* ms-ris-<key>-<rev>.json     RIS temp-save receipts for one draft revision.
* ms-read-<key>-<rev>.json    physician progress (reading, sent, completed).
* ms-list-<day>-<rev>.json    the day's worklist index: batch, exam day, order
                              and the hashed case key for every confirmed order.
* ms-exam-<key>-<rev>.json    the exam day that counts for one order, see
                              exam_day. All records above need it before they
                              are written.

Every file is a new version created with an exclusive same-directory rename;
nothing is ever overwritten. A writer names the revision it read, and a newer
revision on disk raises Conflict so the user re-checks first. File names and
contents hold only the SHA-256 case key, never the patient ID or accession, and
no report text, Impression, password or raw identifier is stored. The folder
is not a RIS lock: RIS has no concurrent-update guard of its own.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Sequence

from . import exam_day
from . import prior_sync as sync

RECORD = re.compile(r"ms-(draft|ris|read)-([0-9a-f]{64})-([0-9]{8})\.json")
LIST = re.compile(r"ms-list-([0-9]{8})-([0-9]{8})\.json")
LIMIT = 16384
LIST_LIMIT = 1024 * 1024
SCHEMA = 1

REFERENCE_FIELDS = ("op_site", "surgery", "mass", "note")
REFERENCE_LABELS = {"op_site": "OP site", "surgery": "手術史", "mass": "腫塊位置及大小", "note": "備註"}
REFERENCE_MAX = 200
SOURCES = ("review", "manual")

# RIS receipts. "staging" is written before an automatic write starts, so a
# crash or timeout can never be mistaken for "not yet written".
RIS_STATES = {"staging": "結果待確認", "saved": "RIS 已暫存", "failed": "暫存失敗", "unknown": "結果待確認"}
RIS_SOURCES = ("agent", "manual")
# Physician progress.
READ_STATES = {"reading": "判讀中", "sent": "已送入／待確認", "done_ris": "已完成", "done_manual": "人工確認完成"}
DONE = ("done_ris", "done_manual")

_NATIONAL_ID = re.compile(r"[A-Za-z][1289][0-9]{8}")
_LONG_NUMBER = re.compile(r"[0-9]{7,}")


class Conflict(sync.Conflict):
    """Someone published a newer version first. Reload and check again."""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _timestamp(value: str) -> str:
    if not isinstance(value, str) or datetime.fromisoformat(value).isoformat(timespec="seconds") != value:
        raise ValueError("時間格式無效。")
    return value


def new_op() -> str:
    """An operation id: random, never derived from the patient or the order."""
    return uuid.uuid4().hex


# ------------------------------------------------------------------ reference


@dataclass(frozen=True)
class Reference:
    """Screen-only notes for the physician. Never part of any report output."""
    op_site: str = ""
    surgery: str = ""
    mass: str = ""
    note: str = ""

    def check(self, pid: str = "", acc: str = "") -> None:
        for name in REFERENCE_FIELDS:
            text = getattr(self, name)
            label = REFERENCE_LABELS[name]
            if not isinstance(text, str) or len(text) > REFERENCE_MAX:
                raise ValueError(f"{label}最多 {REFERENCE_MAX} 字。")
            if any(ord(ch) < 32 and ch not in "\t" for ch in text):
                raise ValueError(f"{label}請輸入單行文字。")
            if text != text.strip():
                raise ValueError(f"{label}前後不可有空白。")
            if ((pid and pid in text) or (acc and acc.casefold() in text.casefold())
                    or _NATIONAL_ID.search(text) or _LONG_NUMBER.search(text)):
                raise ValueError(f"{label}請勿輸入病歷號、檢單號或身分證號；日期請寫 YYYY/MM/DD。")

    @classmethod
    def clean(cls, **values: str) -> Reference:
        return cls(**{k: " ".join(str(values.get(k, "")).split()) for k in REFERENCE_FIELDS})

    def lines(self) -> tuple[str, ...]:
        return tuple(f"{REFERENCE_LABELS[k]}：{getattr(self, k)}" for k in REFERENCE_FIELDS if getattr(self, k))


def fingerprint(result: sync.Result, reference: Reference) -> str:
    """Content fingerprint of one prepared draft (prior result + reference)."""
    data = json.dumps({"result": asdict(result), "reference": asdict(reference)},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ records


@dataclass(frozen=True)
class Draft:
    case: sync.Case
    revision: int
    prior_revision: int
    fingerprint: str
    reference: Reference
    assistant: str
    at: str
    source: str = "review"

    def __post_init__(self):
        if (self.revision < 1 or self.prior_revision < 1 or not re.fullmatch("[0-9a-f]{64}", self.fingerprint)
                or self.assistant not in sync.ASSISTANTS or self.source not in SOURCES):
            raise ValueError("備稿資料無效。")
        _timestamp(self.at)
        self.reference.check()


@dataclass(frozen=True)
class Receipt:
    case: sync.Case
    revision: int
    draft_revision: int
    state: str
    op: str
    at: str
    source: str = "agent"

    def __post_init__(self):
        if (self.revision < 1 or self.draft_revision < 1 or self.state not in RIS_STATES
                or not re.fullmatch("[0-9a-f]{32}", self.op) or self.source not in RIS_SOURCES):
            raise ValueError("RIS 回執無效。")
        _timestamp(self.at)


@dataclass(frozen=True)
class Progress:
    case: sync.Case
    revision: int
    draft_revision: int  # 0 when the physician worked without a published draft
    state: str
    op: str
    at: str

    def __post_init__(self):
        if (self.revision < 1 or self.draft_revision < 0 or self.state not in READ_STATES
                or not re.fullmatch("[0-9a-f]{32}", self.op)):
            raise ValueError("醫師進度無效。")
        _timestamp(self.at)


KIND_TYPES = {"draft": Draft, "ris": Receipt, "read": Progress}


def _doc(record) -> dict:
    kind = {Draft: "draft", Receipt: "ris", Progress: "read"}[type(record)]
    doc = {"schema": SCHEMA, "kind": kind, "case": asdict(record.case), "revision": record.revision}
    if kind == "draft":
        doc.update(prior=record.prior_revision, fingerprint=record.fingerprint,
                   reference=asdict(record.reference), assistant=record.assistant,
                   at=record.at, source=record.source)
    elif kind == "ris":
        doc.update(draft=record.draft_revision, state=record.state, op=record.op,
                   at=record.at, source=record.source)
    else:
        doc.update(draft=record.draft_revision, state=record.state, op=record.op, at=record.at)
    return doc


def _encode(record) -> bytes:
    return json.dumps(_doc(record), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _decode(kind: str, data: bytes, key: str, revision: int, expected: sync.Case | None):
    doc = json.loads(data)
    if doc["schema"] != SCHEMA or doc["kind"] != kind or doc["revision"] != revision:
        raise ValueError
    case = sync.Case(doc["case"]["key"], doc["case"]["exam"])
    if case.key != key or (expected is not None and case != expected):
        raise ValueError
    if kind == "draft":
        record = Draft(case, revision, doc["prior"], doc["fingerprint"], Reference(**doc["reference"]),
                       doc["assistant"], doc["at"], doc["source"])
    elif kind == "ris":
        record = Receipt(case, revision, doc["draft"], doc["state"], doc["op"], doc["at"], doc["source"])
    else:
        record = Progress(case, revision, doc["draft"], doc["state"], doc["op"], doc["at"])
    # Same canonical bytes, or the file was not produced by this writer.
    if _encode(record) != data:
        raise ValueError
    return record


def _path(folder: Path, kind: str, key: str, revision: int) -> Path:
    return folder / f"ms-{kind}-{key}-{revision:08}.json"


def _read_file(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("協作檔無效，請核對資料夾。")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("協作檔超過上限。")
    return data


def read_record(folder: Path, kind: str, case: sync.Case, revision: int):
    """Read exactly one revision. Never falls back to another one."""
    data = _read_file(_path(folder, kind, case.key, revision), LIMIT)
    try:
        return _decode(kind, data, case.key, revision, case)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("協作檔損壞或與本次檢查不符，已停止載入。") from None


@dataclass
class Listing:
    """One directory listing: newest revision per record kind and case."""
    priors: dict[str, int] = field(default_factory=dict)
    latest: dict[str, dict[str, int]] = field(default_factory=lambda: {k: {} for k in KIND_TYPES})
    lists: dict[str, int] = field(default_factory=dict)  # YYYYMMDD -> newest revision
    exams: dict[str, int] = field(default_factory=dict)  # case key -> newest revision, see exam_day

    def revision(self, kind: str, key: str) -> int:
        return self.latest[kind].get(key, 0)


def listing(folder: Path) -> Listing:
    # A missing or unreadable folder raises: it must never look empty.
    out = Listing()
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            match = sync.FILE.fullmatch(name)
            if match:
                key, rev = match.group(1), int(match.group(2))
                out.priors[key] = max(out.priors.get(key, 0), rev)
                continue
            match = RECORD.fullmatch(name)
            if match:
                kind, key, rev = match.group(1), match.group(2), int(match.group(3))
                out.latest[kind][key] = max(out.latest[kind].get(key, 0), rev)
                continue
            match = LIST.fullmatch(name)
            if match:
                day, rev = match.group(1), int(match.group(2))
                out.lists[day] = max(out.lists.get(day, 0), rev)
                continue
            match = exam_day.FILE.fullmatch(name)
            if match:
                key, rev = match.group(1), int(match.group(2))
                out.exams[key] = max(out.exams.get(key, 0), rev)
    return out


def latest(folder: Path, kind: str, case: sync.Case, known: Listing | None = None):
    revision = (known or listing(folder)).revision(kind, case.key)
    return read_record(folder, kind, case, revision) if revision else None


def _append(folder: Path, record) -> None:
    kind = {Draft: "draft", Receipt: "ris", Progress: "read"}[type(record)]
    current = listing(folder).revision(kind, record.case.key)
    if current != record.revision - 1:
        raise Conflict("已有更新的版本，請重新整理並核對。")
    data = _encode(record)
    if len(data) > LIMIT or record.revision > 99999999:
        raise ValueError("資料超出上限，未發布。")
    try:
        exam_day.hold(folder, record.case)
    except sync.Conflict as exc:
        raise Conflict(str(exc)) from None
    try:
        sync._publish(_path(folder, kind, record.case.key, record.revision), data)
    except FileExistsError:
        raise Conflict("另一台電腦已更新，請重新整理並核對。") from None


# ------------------------------------------------------------------ drafts


@dataclass(frozen=True)
class Published:
    """A complete draft: the draft record and the exact prior revision it names."""
    draft: Draft
    prior: sync.Snapshot

    @property
    def case(self) -> sync.Case:
        return self.draft.case

    @property
    def result(self) -> sync.Result:
        return self.prior.result


def read_draft(folder: Path, case: sync.Case, revision: int | None = None,
               known: Listing | None = None) -> Published | None:
    """The newest (or the named) draft with its own prior revision, never mixed."""
    if revision is None:
        revision = (known or listing(folder)).revision("draft", case.key)
        if not revision:
            return None
    draft = read_record(folder, "draft", case, revision)
    try:
        prior = sync._read_version(folder, case.key, draft.prior_revision, case)
    except (OSError, ValueError):
        raise ValueError("備稿引用的舊片版本無法讀取，請重新核對。") from None
    if prior.result is None or fingerprint(prior.result, draft.reference) != draft.fingerprint:
        raise ValueError("備稿與引用的舊片版本不一致，請重新核對。")
    return Published(draft, prior)


def publish_draft(folder: Path, case: sync.Case, *, prior_base: sync.Snapshot, draft_base: int,
                  result: sync.Result, reference: Reference, assistant: str,
                  source: str = "review", pid: str = "", acc: str = "") -> Published:
    """Write the prior first, then commit the draft. Only the last step makes it ready."""
    if prior_base.case != case:
        raise Conflict("核對的個案已改變，請重新載入。")
    if assistant not in sync.ASSISTANTS:
        raise ValueError("請選擇打字員。")
    if result.state == "failed":
        raise ValueError("查詢失敗須人工補核，請補登舊片或選擇首篩／無舊片。")
    reference.check(pid, acc)
    result.validate(case)
    if listing(folder).revision("draft", case.key) != draft_base:
        raise Conflict("已有更新的備稿，請重新整理並核對。")
    prior = sync.publish(folder, prior_base, result, assistant=assistant)
    draft = Draft(case, draft_base + 1, prior.revision, fingerprint(prior.result, reference),
                  reference, assistant, _now(), source)
    _append(folder, draft)
    return Published(draft, prior)


# ------------------------------------------------------------------ receipts and progress


def add_receipt(folder: Path, case: sync.Case, draft_revision: int, state: str, op: str,
                *, base: int, source: str = "agent") -> Receipt:
    receipt = Receipt(case, base + 1, draft_revision, state, op, _now(), source)
    _append(folder, receipt)
    return receipt


def receipts(folder: Path, case: sync.Case, known: Listing | None = None) -> list[Receipt]:
    """Every receipt, oldest first. The ledger that enforces one write per draft revision."""
    newest = (known or listing(folder)).revision("ris", case.key)
    return [read_record(folder, "ris", case, rev) for rev in range(1, newest + 1)]


def add_progress(folder: Path, case: sync.Case, draft_revision: int, state: str,
                 *, base: int, op: str | None = None) -> Progress:
    progress = Progress(case, base + 1, draft_revision, state, op or new_op(), _now())
    _append(folder, progress)
    return progress


# ------------------------------------------------------------------ worklist index


@dataclass(frozen=True)
class Entry:
    key: str
    exam: str
    seq: int     # import order, 1-based, never reused
    batch: int   # 1-based import batch for the day

    def __post_init__(self):
        sync.Case(self.key, self.exam)
        if self.seq < 1 or self.batch < 1:
            raise ValueError("名單索引無效。")


@dataclass(frozen=True)
class WorkList:
    day: str  # YYYY-MM-DD, the import day
    revision: int
    entries: tuple[Entry, ...]
    batches: int

    def __post_init__(self):
        sync.day(self.day)
        keys = [e.key for e in self.entries]
        seqs = [e.seq for e in self.entries]
        if (len(set(keys)) != len(keys) or len(set(seqs)) != len(seqs)
                or any(e.batch > self.batches for e in self.entries) or self.revision < 1):
            raise ValueError("名單索引無效。")

    def by_key(self) -> dict[str, Entry]:
        return {e.key: e for e in self.entries}


def _list_path(folder: Path, day: str, revision: int) -> Path:
    return folder / f"ms-list-{day.replace('-', '')}-{revision:08}.json"


def _encode_list(work: WorkList) -> bytes:
    doc = {"schema": SCHEMA, "kind": "list", "day": work.day, "revision": work.revision,
           "batches": work.batches, "entries": [asdict(e) for e in work.entries]}
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read_list(folder: Path, day: str, known: Listing | None = None) -> WorkList | None:
    """Newest index for the day, or None when nothing was imported that day."""
    day = sync.day(day)
    revision = (known or listing(folder)).lists.get(day.replace("-", ""), 0)
    if not revision:
        return None
    data = _read_file(_list_path(folder, day, revision), LIST_LIMIT)
    try:
        doc = json.loads(data)
        if doc["schema"] != SCHEMA or doc["kind"] != "list" or doc["revision"] != revision or doc["day"] != day:
            raise ValueError
        work = WorkList(day, revision, tuple(Entry(**e) for e in doc["entries"]), doc["batches"])
        if _encode_list(work) != data:
            raise ValueError
        return work
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("名單索引損壞，已停止載入。") from None


def merge_list(base: WorkList | None, day: str, cases: list[sync.Case], *,
               exams: dict[str, str] | None = None) -> WorkList:
    """Merge by order: existing orders keep their number and batch; new ones go last.

    `exams`: case key -> the exam day that counts for this order, whatever the index or
    `cases` say. Without one an existing order keeps the day it has in the index."""
    day = sync.day(day)
    exams = exams or {}
    entries = [replace(e, exam=exams.get(e.key, e.exam)) for e in (base.entries if base else ())]
    known = {e.key for e in entries}
    batches = base.batches if base else 0
    seq = max((e.seq for e in entries), default=0)
    fresh = []
    for case in cases:
        if case.key in known:
            continue
        known.add(case.key)
        seq += 1
        fresh.append(Entry(case.key, exams.get(case.key, case.exam), seq, batches + 1))
    if fresh:
        batches += 1
    return WorkList(day, (base.revision if base else 0) + 1, tuple(entries + fresh), batches)


@dataclass(frozen=True)
class ExamConflict:
    """A worklist row whose exam day differs from the published index. Screen only."""
    pid: str
    acc: str
    listed: str
    imported: str
    # The order already has records made for another exam day. They could not be read under the
    # imported one, so the index alone must not be changed.
    locked: bool = False


def exam_conflicts(folder: Path, work: WorkList, rows) -> list[ExamConflict]:
    listed, out = work.by_key(), {}
    for r in rows:
        case = sync.Case.identify(r.pid, r.acc, r.exam)
        if case.key in listed and listed[case.key].exam != case.exam:
            out[case.key] = ExamConflict(r.pid, r.acc, listed[case.key].exam, case.exam)
    days = exam_day.known_days(folder, out) if out else {}
    return [replace(c, locked=key in days and days[key].final) for key, c in out.items()]


LIST_EXAMS_DIFFER = (
    "筆檢單已在 NAS 名單內，但檢查日期與本次匯入不同。NAS 名單仍為原日期，醫師端可能看到舊日期。"
    "這些檢單在審核清單標示「日期衝突」，不能以新日期發布。請核對檢查日期後重新匯入名單，並確認更新。"
)
LIST_EXAMS_LOCKED = (
    "筆檢單的檢查日期與本次匯入不同，但已有以其他檢查日期發布的舊片完成紀錄、備稿或判讀進度，程式未更改名單日期。"
    "只改名單日期會使原紀錄無法讀取。原紀錄保持不變，這些檢單在審核清單標示「日期衝突」，可點選檢視原紀錄，"
    "不能以新日期發布。請核對 RIS 的檢查日期並人工處理："
)


LOCKED_SHOWN = 20  # more would not fit on the screen


def exam_warning(conflicts: list[ExamConflict]) -> str:
    """What the assistant has to know about exam days that were not changed in the index."""
    open_ = [c for c in conflicts if not c.locked]
    locked = [c for c in conflicts if c.locked]
    lines = [f"{len(open_)} {LIST_EXAMS_DIFFER}"] if open_ else []
    if locked:
        lines.append(f"{len(locked)} {LIST_EXAMS_LOCKED}")
        lines += [f"　{c.pid}　{c.acc}　名單 {c.listed}，本次匯入 {c.imported}" for c in locked[:LOCKED_SHOWN]]
        if len(locked) > LOCKED_SHOWN:
            lines.append(f"　其餘 {len(locked) - LOCKED_SHOWN} 筆請見審核清單中標示「日期衝突」的列。")
    return "\n".join(lines)


LIST_NOT_CONNECTED = (
    "未連線至 NAS 共用資料夾，當日名單索引尚未發布，醫師端協作清單看不到今天匯入的名單。"
    "PACS 查詢結果已保存在本機。請重新選擇資料夾，連線後重新匯入名單。"
)
LIST_PUBLISH_FAILED = (
    "當日名單索引寫入 NAS 共用資料夾失敗，醫師端協作清單可能看不到今天匯入的名單。"
    "PACS 查詢結果已保存在本機，逐筆核對不受影響。"
    "請確認共用資料夾可寫入後，重新匯入名單。"
)


def publish_day_list(folder: Path | None, rows, day: str, *, confirmed: Sequence[ExamConflict] = (),
                     conflicts: list[ExamConflict] | None = None) -> str:
    """Publish the day's index right after the PACS batch query.

    Returns "" on success, or when no shared folder is configured. On failure
    the error is logged and a Traditional Chinese warning for the assistant is
    returned instead of being swallowed, so the window can show it.

    `confirmed` are the exam days the assistant agreed to correct, one by one. An
    order that is listed with yet another day by now, or that has records made for
    the listed day, is not changed. All orders still listed with another exam day
    are added to `conflicts` for the caller to ask about; without `conflicts` they
    are part of the warning.
    """
    if not folder:
        return ""
    try:
        cases = [sync.Case.identify(r.pid, r.acc, r.exam) for r in rows]
        exams = {sync.Case.identify(c.pid, c.acc, c.imported).key: (c.listed, c.imported) for c in confirmed}
        work = publish_list(Path(folder), day, cases, exams=exams)
        found = exam_conflicts(Path(folder), work, rows)
    except Exception as exc:  # never let the index break the PACS review result
        logging.getLogger(__name__).warning(
            "daily list index (ms-list) publish failed: %s", exc, exc_info=True)
        detail = str(exc).strip()
        return LIST_PUBLISH_FAILED + (f"\n原因：{detail}" if detail else "")
    if conflicts is not None:
        conflicts.extend(found)
        return ""
    return exam_warning(found)


def publish_list(folder: Path, day: str, cases: list[sync.Case], attempts: int = 3, *,
                 exams: dict[str, tuple[str, str]] | None = None) -> WorkList:
    """Publish the day's index after the assistant confirmed the checked orders.

    A peer's concurrent publish is merged, never overwritten. Returns the
    current index even when nothing new had to be added. `exams`: case key -> (exam
    day the assistant saw in the index, corrected day), for orders to pass to
    exam_day.correct; the index always follows the exam day that counts for an order.
    """
    for key, (seen, corrected) in (exams or {}).items():
        exam_day.correct(folder, key, seen, corrected)
    for _ in range(attempts):
        base = read_list(folder, day)  # first: what counts may only be newer than that
        days = exam_day.known_days(folder, [case.key for case in cases])
        merged = merge_list(base, day, cases, exams={key: d.exam for key, d in days.items() if d.exam})
        if base and merged.entries == base.entries:
            return base
        data = _encode_list(merged)
        if len(data) > LIST_LIMIT:
            raise ValueError("名單索引超出上限。")
        try:
            sync._publish(_list_path(folder, day, merged.revision), data)
        except FileExistsError:
            continue
        return merged
    raise Conflict("名單索引同時被更新，請重新整理後再匯入。")
