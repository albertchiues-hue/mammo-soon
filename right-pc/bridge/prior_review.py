"""Local review store for batch prior lookups (assistant PC only).

A batch run (prior_batch) writes one record per worklist row here, under the
user's LOCALAPPDATA. Nothing reaches the shared folder until the assistant has
checked a record in the review window and publishes it. The local record keeps
the automatic result as read from PACS: the assistant's edits go only to the
shared folder, never back into the local record. Records hold the
patient ID, accession, exam day and, per prior, the date, report status,
BI-RADS category and the report's Impression section only.

Published records are deleted KEEP_PUBLISHED_DAYS after publishing; records
never published are deleted KEEP_PENDING_DAYS after the batch that made them.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from . import prior_sync as sync

KEEP_PUBLISHED_DAYS = 7
KEEP_PENDING_DAYS = 14
_NAME = re.compile(r"review-([0-9a-f]{64})\.json")
LIMIT = 1024 * 1024


class Exists(ValueError):
    """The shared folder already has a result for this case."""

    def __init__(self, snapshot: sync.Snapshot):
        super().__init__("共用資料夾已有這筆的發布結果。")
        self.snapshot = snapshot


def store_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "MammoSoonRisBridge" / "prior-review"


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


@dataclass
class Item:
    taken: str              # YYYY-MM-DD
    report: str             # sync.REPORTS key
    grade: str = ""         # as reviewed (pre-filled from auto)
    auto: str = ""          # as read by PacsBatch.exe, kept for reference
    impression: str = ""    # Impression/IMP/Conclusion section, may be ""
    source: str = "unknown"

    def prior(self) -> sync.Prior:
        return sync.Prior(self.taken, self.source, self.report,
                          self.grade if self.report == "reported" else "")


@dataclass
class Record:
    pid: str
    acc: str
    exam: str               # YYYY-MM-DD
    state: str              # sync.STATES key
    reason: str = ""        # failure label for the reviewer
    priors: list[Item] = field(default_factory=list)
    created: str = ""
    status: str = "pending"  # "pending" | "published"
    published: str = ""

    @property
    def case(self) -> sync.Case:
        return sync.Case.identify(self.pid, self.acc, self.exam)

    def result(self) -> sync.Result:
        priors = tuple(sorted((p.prior() for p in self.priors), key=lambda p: p.taken, reverse=True))
        state = self.state
        if state != "failed":
            state = "found" if priors else "none"
        elif priors:
            raise ValueError("查詢失敗時不能有舊片，請改為「有舊片」或移除舊片。")
        result = sync.Result(state, priors)
        result.validate(self.case)
        return result


def _path(folder: Path, record: Record) -> Path:
    return folder / f"review-{record.case.key}.json"


def save(record: Record, folder: Path | None = None) -> None:
    folder = folder or store_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target = _path(folder, record)
    data = json.dumps(asdict(record), ensure_ascii=False, indent=1).encode("utf-8")
    if len(data) > LIMIT:
        raise ValueError("此筆資料超過本機儲存上限。")
    sync._publish(target, data, replace=True)


def delete(record: Record, folder: Path | None = None) -> None:
    _path(folder or store_dir(), record).unlink(missing_ok=True)


def _load(path: Path) -> Record | None:
    try:
        if path.stat().st_size > LIMIT:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["priors"] = [Item(**p) for p in raw.get("priors", [])]
        record = Record(**raw)
        if _path(path.parent, record) != path:
            return None
        return record
    except (OSError, ValueError, TypeError, KeyError):
        return None


def load_all(folder: Path | None = None) -> list[Record]:
    folder = folder or store_dir()
    if not folder.is_dir():
        return []
    records = []
    for entry in folder.iterdir():
        if _NAME.fullmatch(entry.name):
            record = _load(entry)
            if record:
                records.append(record)
    records.sort(key=lambda r: (r.status != "pending", r.exam, r.created, r.pid))
    return records


def purge(folder: Path | None = None, now: datetime | None = None) -> int:
    """Delete expired records and legacy review scratch files. Returns how many."""
    folder = folder or store_dir()
    now = now or datetime.now()
    if not folder.is_dir():
        return 0
    removed = 0
    for entry in folder.iterdir():
        if entry.name.startswith("review-") and entry.suffix == ".tmp":
            entry.unlink(missing_ok=True)
            removed += 1
            continue
        if not _NAME.fullmatch(entry.name):
            continue
        record = _load(entry)
        if record is None:
            continue
        try:
            if record.status == "published":
                expired = datetime.fromisoformat(record.published) + timedelta(days=KEEP_PUBLISHED_DAYS) < now
            else:
                expired = datetime.fromisoformat(record.created) + timedelta(days=KEEP_PENDING_DAYS) < now
        except (TypeError, ValueError):
            continue
        if expired:
            entry.unlink(missing_ok=True)
            removed += 1
    return removed


def save_batch(rows, people, outcomes, reasons=lambda reason: reason,
               folder: Path | None = None) -> dict[str, int]:
    """Store one pending record per worklist row that the batch reached.

    A new batch replaces an earlier record of the same case, including its
    review edits, because the PACS result may have changed.
    """
    index = {pid: i for i, (pid, _) in enumerate(people)}
    counts = {"found": 0, "none": 0, "failed": 0, "errors": 0}
    created = _now()
    for row in rows:
        out = outcomes[index[row.pid]]
        if not out.state:
            continue
        try:
            exam = sync.day(row.exam)
            items = []
            for taken, report, grade, impression in out.priors:
                day = sync.day(taken)
                if day < exam:
                    items.append(Item(day, report, grade, grade, impression))
            items.sort(key=lambda p: p.taken, reverse=True)
            state = "failed" if out.state == "failed" else ("found" if items else "none")
            record = Record(row.pid, row.acc, exam, state,
                            reasons(out.reason) if state == "failed" else "", items, created)
            record.result()  # validate before storing
            save(record, folder)
        except (ValueError, OSError):
            counts["errors"] += 1
            continue
        counts[state] += 1
    return counts


def publish(record: Record, shared: Path, confirmed: sync.Snapshot | None = None,
            folder: Path | None = None) -> sync.Snapshot:
    """Publish a reviewed record to the shared folder and mark it published.

    Only the status changes locally: the stored record keeps the automatic
    result, whatever was edited in `record` before publishing.

    A replacement must use the exact snapshot shown to the reviewer.
    """
    path = _path(folder or store_dir(), record)
    stored = _load(path)
    if stored is None or stored.created != record.created or stored.case != record.case:
        raise sync.Conflict("本機紀錄已更新，請重新整理並核對。")
    result = record.result()
    base = confirmed or sync.read(shared, record.case)
    if base.case != record.case:
        raise sync.Conflict("核對的個案已改變，請重新載入。")
    if base.result is not None and confirmed is None:
        raise Exists(base)
    snapshot = sync.publish(shared, base, result)
    if _load(path) != stored:
        raise sync.Conflict("共用資料已發布。本機紀錄有更新，請重新整理。")
    done = replace(stored, status="published", published=_now())
    save(done, folder)
    return snapshot
