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
* ms-why-<key>-<rev>.json     the reason code of that receipt, next to it. Programs that
                              do not know it still read the receipt.
* ms-link-<key>.json          the case key of an order's PACS image accession, naming the
                              one of its RIS screen accession, which every record uses.
* ms-moved-<key>-<rev>.json   that very prior revision under the PACS accession was looked at and the
                              RIS order was published from there on. Without it the revision still
                              waits for somebody, linked or not.
* ms-side-<key>-<rev>.json    which breasts PACS holds images of for exactly this examination
                              (B, R, L, or "" when that is unclear), written after the prior
                              or draft revision it names and valid for that one only. Apart
                              from the mastectomy history in the draft, which is not the same.
* ms-text-<key>-<rev>.json    fingerprint of the text an automatic temp-save was about to
                              write, next to its "staging" receipt.
* ms-list-<day>-<rev>.json    the day's worklist index: batch, exam day, order
                              and the hashed case key for every confirmed order.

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
import tempfile
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import prior_sync as sync

RECORD = re.compile(r"ms-(draft|ris|read)-([0-9a-f]{64})-([0-9]{8})\.json")
LIST = re.compile(r"ms-list-([0-9]{8})-([0-9]{8})\.json")
LINK = re.compile(r"ms-link-([0-9a-f]{64})\.json")
SIDE = re.compile(r"ms-side-([0-9a-f]{64})-([0-9]{8})\.json")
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
# Why a write failed or stayed unclear: a fixed code, never free text. It is written to its own
# file, so that every receipt keeps the exact schema 1 bytes older programs insist on. Schema 2,
# a receipt with the reason inside, is only read: builds before this one wrote it.
RIS_REASON = re.compile(r"[A-Z][A-Z0-9_]{0,39}")
RIS_REASON_SCHEMA = 2
RIS_REASON_TEXT = {
    "EXISTING_TEXT": "RIS 不是空白，未寫入，請人工處理",
    "ORDER_NAME_MISMATCH": "RIS 目前醫囑名稱不符或不唯一",
    "STATUS_NOT_STAGEABLE": "RIS 狀態為既有暫存、完成、鎖定或未知，請人工處理",
    "PATIENT_MISMATCH": "RIS 目前病歷號不符",
    "ACCESSION_MISMATCH": "RIS 目前檢單號不符",
    "EXAM_DATE_MISMATCH": "RIS 目前攝影日不符",
    "FOCUS_CHANGED": "RIS 焦點已改變，已還原原內容",
    "BUTTON_NOT_FOUND": "找不到已驗證的暫存按鈕",
    "BUTTON_NOT_UNIQUE": "暫存按鈕不唯一",
    "BUTTON_MOVED": "暫存按鈕位置與驗證時不同",
    "BUTTON_DISABLED": "暫存按鈕無法使用",
    "DIALOG_OPEN": "RIS 有未關閉的對話框",
    "BRIDGE_NOT_RUNNING": "RIS 未連線",
    "EDT_TIMEOUT": "RIS 忙碌中",
    "RIS_PROCESS_UNCERTAIN": "無法確認 RIS 外掛所屬程式",
    "RIS_INSTANCE_CHANGED": "RIS 已重開或換到另一個視窗程式",
    "BAD_REPORT": "備稿文字與醫囑名稱或範本不符",
    "EDITOR_MISMATCH": "Exam 欄與院內驗證時不同",
    "ROW_MOVED": "暫存後 RIS 已跳到其他檢單",
    "TARGET_CHANGED": "寫入後 RIS 檢單已改變，未按暫存",
    "TEXT_CHANGED": "RIS 內容在過程中改變",
    "NO_RECEIPT": "沒有收到暫存回執",
    "RECEIPT_MISMATCH": "回執與本次操作不符",
}


def reason_text(code: str) -> str:
    return RIS_REASON_TEXT.get(code, code)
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


def shared_now(folder: Path) -> float:
    """The shared folder's own clock: the time it gives a file written right now.

    Every computer sees the same one, whatever its own clock says. Raises OSError without an answer.
    """
    fd, name = tempfile.mkstemp(dir=folder, prefix=".ms-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(b"0")
            out.flush()
            os.fsync(out.fileno())
        return os.stat(name).st_mtime
    finally:
        Path(name).unlink(missing_ok=True)


def batch_stamp(folder: Path) -> str:
    """The time on the shared folder's own clock (UTC), to order PACS batches of several computers.

    "" without an answer. Evidence with no stamp is neither older nor newer than any other.
    """
    try:
        now = datetime.fromtimestamp(shared_now(folder), timezone.utc)
    except (OSError, ValueError, OverflowError):
        return ""
    return now.replace(tzinfo=None).isoformat(timespec="microseconds")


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
    reason: str = ""

    def __post_init__(self):
        if (self.revision < 1 or self.draft_revision < 1 or self.state not in RIS_STATES
                or not re.fullmatch("[0-9a-f]{32}", self.op) or self.source not in RIS_SOURCES
                or (self.reason and (self.state not in ("failed", "unknown")
                                     or not RIS_REASON.fullmatch(self.reason)))):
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
        if record.reason:
            doc.update(schema=RIS_REASON_SCHEMA, reason=record.reason)
    else:
        doc.update(draft=record.draft_revision, state=record.state, op=record.op, at=record.at)
    return doc


def _encode(record) -> bytes:
    return json.dumps(_doc(record), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _decode(kind: str, data: bytes, key: str, revision: int, expected: sync.Case | None):
    doc = json.loads(data)
    schema = RIS_REASON_SCHEMA if kind == "ris" and "reason" in doc else SCHEMA
    if doc["schema"] != schema or doc["kind"] != kind or doc["revision"] != revision:
        raise ValueError
    case = sync.Case(doc["case"]["key"], doc["case"]["exam"])
    if case.key != key or (expected is not None and case != expected):
        raise ValueError
    if kind == "draft":
        record = Draft(case, revision, doc["prior"], doc["fingerprint"], Reference(**doc["reference"]),
                       doc["assistant"], doc["at"], doc["source"])
    elif kind == "ris":
        record = Receipt(case, revision, doc["draft"], doc["state"], doc["op"], doc["at"], doc["source"],
                         doc.get("reason", ""))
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
    links: set[str] = field(default_factory=set)         # case keys that name another one
    sides: dict[str, int] = field(default_factory=dict)  # newest imaged-side record per case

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
            match = LINK.fullmatch(name)
            if match:
                out.links.add(match.group(1))
                continue
            match = SIDE.fullmatch(name)
            if match:
                key, rev = match.group(1), int(match.group(2))
                out.sides[key] = max(out.sides.get(key, 0), rev)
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


def _why_doc(receipt: Receipt, reason: str) -> bytes:
    return json.dumps({"schema": SCHEMA, "kind": "why", "key": receipt.case.key, "revision": receipt.revision,
                       "op": receipt.op, "state": receipt.state, "reason": reason},
                      sort_keys=True, separators=(",", ":")).encode()


def add_receipt(folder: Path, case: sync.Case, draft_revision: int, state: str, op: str,
                *, base: int, source: str = "agent", reason: str = "") -> Receipt:
    receipt = Receipt(case, base + 1, draft_revision, state, op, _now(), source, reason)
    plain = replace(receipt, reason="")
    _append(folder, plain)
    if reason:
        try:  # only an explanation: the receipt above already counts
            sync._publish(_path(folder, "why", case.key, receipt.revision), _why_doc(plain, reason))
        except OSError:
            logging.getLogger(__name__).warning("RIS receipt reason (ms-why) not stored", exc_info=True)
    return receipt


def _with_reason(folder: Path, receipt: Receipt) -> Receipt:
    """The receipt with the reason stored for exactly it. Without a usable one it stays as it is."""
    if receipt.reason or receipt.state not in ("failed", "unknown"):
        return receipt
    try:
        data = _read_file(_path(folder, "why", receipt.case.key, receipt.revision), LIMIT)
        reason = json.loads(data)["reason"]
        return replace(receipt, reason=reason) if _why_doc(receipt, reason) == data else receipt
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return receipt


def receipts(folder: Path, case: sync.Case, known: Listing | None = None) -> list[Receipt]:
    """Every receipt, oldest first. The ledger that enforces one write per draft revision."""
    newest = (known or listing(folder)).revision("ris", case.key)
    return [_with_reason(folder, read_record(folder, "ris", case, rev)) for rev in range(1, newest + 1)]


def stored_seconds(folder: Path, receipt: Receipt) -> float:
    """How long ago this receipt was stored, by the shared folder's clock only."""
    return shared_now(folder) - _path(folder, "ris", receipt.case.key, receipt.revision).stat().st_mtime


# In place of a fingerprint: a temp-save may have left a text in RIS that nobody can recognise.
UNKNOWN_TEXT = "?"


def text_mark(lines) -> str:
    """"<number of lines>:<SHA-256>" of a text, blank lines and extra spaces aside."""
    lines = [line for line in (" ".join(raw.split()) for raw in lines) if line]
    return f"{len(lines)}:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _text_doc(receipt: Receipt, mark: str) -> bytes:
    return json.dumps({"schema": SCHEMA, "kind": "text", "case": asdict(receipt.case), "revision": receipt.revision,
                       "op": receipt.op, "draft": receipt.draft_revision, "text": mark},
                      sort_keys=True, separators=(",", ":")).encode()


def record_text(folder: Path, intent: Receipt, text: str) -> None:
    """Keep the fingerprint of the text the operation of `intent` is about to write. Never the text."""
    sync._publish(_path(folder, "text", intent.case.key, intent.revision),
                  _text_doc(intent, text_mark(text.splitlines())))


def staged_texts(folder: Path, case: sync.Case) -> tuple[str, ...]:
    """Fingerprints of every text a temp-save may have left in RIS, UNKNOWN_TEXT for a lost one.

    () only when nothing was temp-saved by this program. Known failures wrote nothing.
    """
    every = receipts(folder, case)
    finals = {r.op: r.state for r in every}
    marks = []
    for intent in every:
        if intent.state != "staging" or finals[intent.op] == "failed":
            continue
        try:
            data = _read_file(_path(folder, "text", case.key, intent.revision), LIMIT)
            mark = json.loads(data)["text"]
            if _text_doc(intent, mark) != data:
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            mark = UNKNOWN_TEXT  # damaged, or from a build that did not keep it
        if mark not in marks:
            marks.append(mark)
    return tuple(marks)


def add_progress(folder: Path, case: sync.Case, draft_revision: int, state: str,
                 *, base: int, op: str | None = None) -> Progress:
    progress = Progress(case, base + 1, draft_revision, state, op or new_op(), _now())
    _append(folder, progress)
    return progress


# ------------------------------------------------------------------ one order, two accessions


BAD_LINK = "檢單對照檔損壞或與本次檢查不符，請人工核對。"
LINK_CLASH = "RIS 目前檢單號已登記為另一張檢單的 PACS 單號，請人工核對，未自動對應。"


def _link_doc(alias: str, case: sync.Case) -> bytes:
    return json.dumps({"schema": SCHEMA, "kind": "link", "key": alias, "case": asdict(case)},
                      sort_keys=True, separators=(",", ":")).encode()


def link(folder: Path, alias: sync.Case, case: sync.Case) -> None:
    """Record that `alias`, the PACS image form, is the order `case`.

    Only for a pair that was verified on one RIS row. A link is never changed. An accession that
    has a draft, receipts or physician progress of its own is an order in RIS, not a PACS form.
    """
    if alias.key == case.key or alias.exam != case.exam:
        raise ValueError("檢單對照無效。")
    known = listing(folder)
    refuse_alias(case, known)
    if alias.key not in known.links and any(known.revision(kind, alias.key) for kind in KIND_TYPES):
        raise ValueError("這張檢單的 PACS 單號另有自己的協作紀錄，請人工核對。")
    try:
        sync._publish(folder / f"ms-link-{alias.key}.json", _link_doc(alias.key, case))
    except FileExistsError:
        if resolve(folder, alias) != case:
            raise ValueError("這張檢單的 PACS 單號已對應到其他檢單，請人工核對。") from None


def resolve(folder: Path, case: sync.Case, known: Listing | None = None) -> sync.Case:
    """The case that holds this order's records: itself unless a link names another one."""
    if case.key not in (known or listing(folder)).links:
        return case
    target = _read_link(folder, case.key)
    if target.exam != case.exam:
        raise ValueError(BAD_LINK)
    return target


def refuse_alias(case: sync.Case, known: Listing) -> None:
    """`case` comes from the RIS screen itself, so it may not also be another order's PACS form."""
    if case.key in known.links:
        raise ValueError(LINK_CLASH)


def linked_key(folder: Path, key: str) -> str:
    return _read_link(folder, key).key


def _read_link(folder: Path, key: str) -> sync.Case:
    data = _read_file(folder / f"ms-link-{key}.json", LIMIT)
    try:
        target = sync.Case(**json.loads(data)["case"])
        if _link_doc(key, target) != data:
            raise ValueError
        return target
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError(BAD_LINK) from None


def _moved_path(folder: Path, seen: sync.Snapshot) -> Path:
    return _path(folder, "moved", seen.case.key, seen.revision)


def _moved_doc(alias: sync.Case, revision: int, case: sync.Case) -> bytes:
    return json.dumps({"schema": SCHEMA, "kind": "moved", "key": alias.key, "revision": revision,
                       "case": asdict(case)}, sort_keys=True, separators=(",", ":")).encode()


def record_moved(folder: Path, seen: sync.Snapshot | None, case: sync.Case) -> None:
    """`case` was published by somebody who had `seen`, the result under its PACS accession, in view.

    Only after publishing. A failure is logged only: `seen` then simply goes on waiting().
    """
    if seen is None or not seen.revision:
        return
    try:
        sync._publish(_moved_path(folder, seen), _moved_doc(seen.case, seen.revision, case))
    except FileExistsError:
        pass
    except OSError:
        logging.getLogger(__name__).warning("PACS accession hand-over (ms-moved) not stored", exc_info=True)


def waiting(folder: Path, alias: sync.Case, case: sync.Case, known: Listing | None = None) -> sync.Snapshot | None:
    """The newest result under the PACS accession `alias` that the order `case` has not taken over.

    The link alone does not end it. The link comes before publishing, and a correction may arrive
    in between, or publishing may fail. None when nothing waits or the alias is another order's.
    """
    known = known or listing(folder)
    revision = known.priors.get(alias.key, 0)
    if not revision:
        return None
    if alias.key in known.links:
        if resolve(folder, alias, known) != case:
            return None
        path = _path(folder, "moved", alias.key, revision)
        try:
            if path.exists() and _read_file(path, LIMIT) == _moved_doc(alias, revision, case):
                return None
        except ValueError:
            pass  # damaged: it proves nothing, so the result still waits
    return sync._read_version(folder, alias.key, revision, alias)


# ------------------------------------------------------------------ imaged side


IMAGED = ("B", "R", "L", "")
BATCH = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{6})?")
# 1 did not say which published version it belonged to, 2 had the time of each computer's own
# clock, which cannot be compared. Neither proves anything.
SIDE_SCHEMA = 3


@dataclass(frozen=True)
class Side:
    """What PACS showed for exactly this examination when one prior or draft revision was published."""
    case: sync.Case
    revision: int
    side: str        # B, R, L or "" when unclear
    prior: int       # the prior_sync revision it was published with
    draft: int       # the draft revision it was published with, 0 for a prior without a draft
    batch: str = ""  # when the PACS batch ran that counted the images, see batch_stamp

    def __post_init__(self):
        if (self.side not in IMAGED or any(type(n) is not int for n in (self.revision, self.prior, self.draft))
                or self.revision < 1 or self.prior < 1 or self.draft < 0 or not isinstance(self.batch, str)
                or (self.batch and not BATCH.fullmatch(self.batch))):
            raise ValueError("攝影側別無效。")


def _side_doc(side: Side) -> bytes:
    return json.dumps({"schema": SIDE_SCHEMA, "kind": "side", **asdict(side)},
                      sort_keys=True, separators=(",", ":")).encode()


def read_side(folder: Path, case: sync.Case, prior: int, draft: int = 0, known: Listing | None = None) -> Side | None:
    """The newest evidence stored for exactly this prior and draft revision, never for another one.

    None when there is none, or when a newer record is unusable: it might have been the one. A
    folder that does not answer raises: no answer is not "nothing there".
    """
    for revision in range((known or listing(folder)).sides.get(case.key, 0), 0, -1):
        try:
            data = _read_file(_path(folder, "side", case.key, revision), LIMIT)
            doc = json.loads(data)
            found = Side(case, revision, doc["side"], doc["prior"], doc["draft"], doc["batch"])
            if _side_doc(found) != data:
                return None
        except (ValueError, TypeError, KeyError, RecursionError):
            return None
        if (found.prior, found.draft) == (prior, draft):
            return found
    return None


def bound_draft(folder: Path, case: sync.Case, prior: int, known: Listing | None = None) -> int:
    """The newest draft when it names exactly this prior revision, else 0."""
    known = known or listing(folder)
    revision = known.revision("draft", case.key)
    return revision if revision and read_record(folder, "draft", case, revision).prior_revision == prior else 0


Version = tuple[sync.Case, int, int]  # case, prior revision, draft revision (0 for none)


def version_in_use(folder: Path, case: sync.Case, prior: int, known: Listing | None = None) -> Version:
    """This prior revision together with the newest draft on it."""
    try:
        return case, prior, bound_draft(folder, case, prior, known)
    except ValueError:
        return case, prior, 0  # a damaged draft is reported where it is read


def merge_sides(one: tuple[str, str], two: tuple[str, str]) -> tuple[str, str]:
    """(side, batch) that counts when both were seen for one examination, in whatever order.

    The newer batch wins. Where the order of two that disagree is unknown, or they are one and the
    same batch, neither side is proven until a later batch says more.
    """
    if one[1] and two[1] and one[1] != two[1]:
        return max(one, two, key=lambda item: item[1])
    return one[0] if one[0] == two[0] else "", max(one[1], two[1])


def record_side(folder: Path, case: sync.Case, side: str, *, prior: int, draft: int = 0, batch: str = "",
                attempts: int = 10) -> Side:
    """Store what the images show, for a revision that is already published. Raises when it cannot.

    Never before publishing: a publication that is refused may not change what the physician gets.
    Each attempt weighs `side` against what counts at that moment, and only one computer can write
    the next revision. So an older batch that comes in last never takes the place of a newer one.
    """
    for _ in range(attempts):
        known = listing(folder)
        old = read_side(folder, case, prior, draft, known)
        now = (side, batch) if old is None else merge_sides((old.side, old.batch), (side, batch))
        if old is not None and (old.side, old.batch) == now:
            return old
        new = Side(case, known.sides.get(case.key, 0) + 1, now[0], prior, draft, now[1])
        try:
            sync._publish(_path(folder, "side", case.key, new.revision), _side_doc(new))
            return new
        except FileExistsError:
            continue
    raise Conflict("影像側別同時被更新，請重新整理並核對。")


def publish_side(folder: Path, case: sync.Case, side: str | None, batch: str, *, prior: int, draft: int,
                 replaced: tuple[Version, ...] = ()) -> bool:
    """Give a version that was just published its image evidence. False when that failed.

    `side` is None when this computer has no PACS query. The evidence of the `replaced` versions
    goes on, read only now: another computer may have added to it meanwhile. In turn, a version
    that was published after this one without having seen this evidence gets it as well, also when
    the order it belongs to was linked only meanwhile.
    """
    try:
        for _ in range(10):
            found = [read_side(folder, *version) for version in replaced if version[1]]
            seen = [(old.side, old.batch) for old in found if old is not None]
            if side is not None:
                seen.append((side, batch))
            if not seen:
                return True
            now = seen[0]
            for other in seen[1:]:
                now = merge_sides(now, other)
            record_side(folder, case, now[0], prior=prior, draft=draft, batch=now[1])
            known = listing(folder)
            home = resolve(folder, case, known)
            newest = version_in_use(folder, home, known.priors.get(home.key, 0), known)
            if not newest[1] or (home == case and newest[1] <= prior and newest[2] <= draft):
                return True
            replaced, side = ((case, prior, draft),), None
            case, prior, draft = newest
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("imaged side (ms-side) not stored", exc_info=True)
    return False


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


def merge_list(base: WorkList | None, day: str, cases: list[sync.Case]) -> WorkList:
    """Merge by order: existing orders keep their number and batch; new ones go last."""
    day = sync.day(day)
    entries = list(base.entries) if base else []
    known = {e.key for e in entries}
    batches = base.batches if base else 0
    seq = max((e.seq for e in entries), default=0)
    fresh = []
    for case in cases:
        if case.key in known:
            continue
        known.add(case.key)
        seq += 1
        fresh.append(Entry(case.key, case.exam, seq, batches + 1))
    if fresh:
        batches += 1
    return WorkList(day, (base.revision if base else 0) + 1, tuple(entries + fresh), batches)


LIST_PUBLISH_FAILED = (
    "當日名單索引寫入 NAS 共用資料夾失敗，醫師端協作清單可能看不到今天匯入的名單。"
    "PACS 查詢結果已保存在本機，逐筆核對不受影響。"
    "請確認共用資料夾可寫入後，重新匯入名單。"
)


def publish_day_list(folder: Path | None, rows, day: str) -> str:
    """Publish the day's index right after the PACS batch query.

    Returns "" on success, or when no shared folder is configured. On failure
    the error is logged and a Traditional Chinese warning for the assistant is
    returned instead of being swallowed, so the window can show it.
    """
    if not folder:
        return ""
    try:
        cases = [sync.Case.identify(r.pid, r.acc, r.exam) for r in rows]
        publish_list(Path(folder), day, cases)
    except Exception as exc:  # never let the index break the PACS review result
        logging.getLogger(__name__).warning(
            "daily list index (ms-list) publish failed: %s", exc, exc_info=True)
        detail = str(exc).strip()
        return LIST_PUBLISH_FAILED + (f"\n原因：{detail}" if detail else "")
    return ""


def publish_list(folder: Path, day: str, cases: list[sync.Case], attempts: int = 3) -> WorkList:
    """Publish the day's index after the assistant confirmed the checked orders.

    A peer's concurrent publish is merged, never overwritten. Returns the
    current index even when nothing new had to be added.
    """
    for _ in range(attempts):
        base = read_list(folder, day)
        merged = merge_list(base, day, cases)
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
