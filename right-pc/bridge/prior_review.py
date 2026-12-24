"""Local review store for batch prior lookups (assistant PC only).

A batch run (prior_batch) writes one record per worklist row here, under the
user's LOCALAPPDATA. Nothing reaches the shared folder until the assistant has
checked a record in the review window and publishes it. The local record keeps
the automatic result as read from PACS: the assistant's edits go only to the
shared folder, never back into the local record. Records hold the
patient ID, accession, exam day and, per prior, the date, report status,
BI-RADS category and the Impression section or the final 15 report lines.

Published records are deleted KEEP_PUBLISHED_DAYS after publishing; records
never published are deleted KEEP_PENDING_DAYS after the batch that made them.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from . import exam_day
from . import handoff_store as store
from . import prior_sync as sync
from .prior_images import Images

KEEP_PUBLISHED_DAYS = 7
KEEP_PENDING_DAYS = 14
_NAME = re.compile(r"review-([0-9a-f]{64})\.json")
LIMIT = 1024 * 1024
MANUAL = (sync.EXTERNAL, *(f"BI-RADS {n}" for n in range(7)))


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
    impression: str = ""    # Impression or report tail, may be ""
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
    sites: tuple[str, ...] = ()
    masses: tuple[str, ...] = ()
    surgery: tuple[str, ...] = ()
    mastectomy: tuple[str, ...] = ()
    study_key: str = ""  # This examination only. Never published.
    images: Images | None = None
    image_error: str = ""
    stamp: str = ""  # when the images were seen by the shared folder's clock, "" unknown (handoff_store.BATCH)
    # The same order was imported with these exam days too: a data anomaly, see exam_day. The record
    # stays as it was before
    other_exams: tuple[str, ...] = ()

    @property
    def case(self) -> sync.Case:
        return sync.Case.identify(self.pid, self.acc, self.exam)

    def result(self) -> sync.Result:
        priors = tuple(sorted((p.prior() for p in self.priors), key=lambda p: p.taken, reverse=True))
        legacy = tuple(s for s in self.sites if s[0] in self.surgery)
        result = sync.Result(self.state, priors, legacy, tuple(self.masses), tuple(self.surgery),
                             tuple(self.mastectomy))
        result.validate(self.case)
        return result

    def insert(self, taken: str, label: str = MANUAL[0]) -> None:
        day = sync.day(taken.strip())
        if label not in MANUAL:
            raise ValueError("請選擇舊片結果。")
        if any(p.taken == day for p in self.priors):
            raise ValueError("已有相同攝影日，請直接修改該筆。")
        item = Item(**asdict(sync.Prior.from_label(day, label)))
        items = sorted([*self.priors, item], key=lambda p: p.taken, reverse=True)
        replace(self, state="found", priors=items).result()
        self.priors, self.state = items, "found"

    def for_review(self, snapshot: sync.Snapshot | None, images=None) -> Record:
        """Edit a copy, preserving local PACS evidence and any previous NAS edits."""
        if snapshot and snapshot.case != self.case:
            raise ValueError("NAS 本次檢查資料不符。")
        result = snapshot.result if snapshot else None
        originals = {p.taken: p for p in self.priors}
        items = []
        for row in sorted((result or self.result()).priors, key=lambda p: p.taken, reverse=True):
            original = originals.get(row.taken, Item(row.taken, row.report))
            items.append(replace(original, source=row.source, report=row.report, grade=row.grade))
        state = result.state if result else self.state
        if not snapshot or not snapshot.completion:
            if state == "none":
                state = "first"
            # PACS reads at most three reports. Leave older uninspected rows intact.
            for item in items[:3]:
                if item.report in ("unknown", "image_only") and not item.impression:
                    item.source, item.report = "external", "image_only"
        work = replace(self, state=state, priors=items)
        if result:
            work = replace(work, sites=result.sites, masses=result.masses,
                           surgery=result.operated_sides, mastectomy=result.mastectomy)
        if (images and self.matches(images) and not work.mastectomy
                and not (snapshot and snapshot.completion)):
            work.mastectomy = images.suggested
        return work

    def matches(self, images) -> bool:
        return (self.study_key == images.key and
                (not images.day or self.exam.replace("-", "") == images.day))


    @property
    def evidence(self) -> tuple:
        """What identifies one PACS query of one examination. A new batch gives another value."""
        return self.pid, self.acc, self.exam, self.created, self.study_key, self.images, self.stamp


def image_conflicts(records) -> set[str]:
    """Study Keys that several records claim. Their image counts belong to nobody for certain."""
    return {key for key, n in Counter(r.study_key for r in records).items() if key and n > 1}


# PACS answered, but not with something that belongs to this examination for certain. The other
# codes only say that no image service was reached.
UNCLEAR_IMAGES = ("MISMATCH", "INVALID", "NOT_FOUND")


def observed_side(record: Record, conflicts=frozenset()) -> str:
    """What PACS showed for exactly this examination: B, R, L, "?" for something that cannot be
    assigned, or "" when it gave no image data at all."""
    images = record.images
    if images is None:
        unclear = record.state != "failed" and record.image_error in UNCLEAR_IMAGES
        return "?" if unclear or (record.study_key and record.study_key in conflicts) else ""
    if (not isinstance(images, Images) or not record.study_key or record.study_key in conflicts
            or not images.day or images.unknown or not record.matches(images)):
        return "?"
    if images.both or (images.right and images.left):
        return "B"
    return "R" if images.right else "L" if images.left else "?"


def counted_side(record: Record, conflicts=frozenset()) -> str:
    """B, R or L from the PACS image counts of exactly this examination, or "" without proof."""
    return observed_side(record, conflicts).replace("?", "")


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
        if raw.get("images") is not None:
            raw["images"] = Images(**raw["images"])
        raw["other_exams"] = tuple(sync.day(day) for day in raw.get("other_exams", ()))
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
               folder: Path | None = None, shared: Path | None = None,
               clock: store.Clock | None = None) -> dict[str, int]:
    """Store one pending record per worklist row that the batch reached.

    `shared` is the shared folder. Its clock puts what was seen in order with what other computers
    saw: per patient, from `clock`, read before the batch, and another reading now. The end of the
    batch says nothing about when one patient was looked at.

    A new batch refreshes the local PACS evidence. Completion and reviewed
    edits are loaded separately from the shared folder. An order that is stored
    with another exam day is not replaced, only marked ("clashes"); day_conflicts() names it.
    """
    index = {pid: i for i, (pid, _) in enumerate(people)}
    counts = {"found": 0, "none": 0, "failed": 0, "errors": 0}
    created, now = _now(), store.read_clock(shared)
    for row in rows:
        out = outcomes[index[row.pid]]
        try:
            exam = sync.day(row.exam)
            before = stored_record(row, folder)
            if before and before.exam != exam:  # also when the query never got to this patient
                save(replace(before, other_exams=tuple(sorted({*before.other_exams, exam}))), folder)
                counts["clashes"] = counts.get("clashes", 0) + 1
                continue
            if not out.state:
                continue
            items = []
            for taken, report, grade, impression in out.priors:
                day = sync.day(taken)
                if day < exam:
                    items.append(Item(day, report, grade, grade, impression))
            items.sort(key=lambda p: p.taken, reverse=True)
            state = "failed" if out.state == "failed" else ("found" if items else "none")
            key = out.study_key(row)
            images, error = out.sides(row)
            stamp = store.seen_between(getattr(out, "began", None), getattr(out, "ended", None), clock, now)
            record = Record(row.pid, row.acc, exam, state,
                            reasons(out.reason) if state == "failed" else "", items, created,
                            study_key=key, images=images, image_error=error, stamp=stamp)
            record.result()  # validate before storing
            save(record, folder)
        except (ValueError, OSError):
            counts["errors"] += 1
            continue
        counts[state] += 1
    return counts


def scan(shared: Path, records) -> tuple[dict[str, sync.Snapshot], set[str]]:
    """({record key: its newest shared result}, record keys that cannot be read), one listing.

    A record under a PACS accession that is linked to a RIS order shows that order's result: it is
    the one everybody uses from then on. Until the order has one, what waits under the PACS
    accession is still shown.
    """
    known = store.listing(shared)
    targets, errors = {}, set()
    for record in records:
        try:
            targets[record.case.key] = store.resolve(shared, record.case, known)
        except (OSError, ValueError):
            errors.add(record.case.key)
    found, bad = sync.scan(shared, list(set(targets.values())))
    snapshots = {}
    for key, case in targets.items():
        if case.key in bad:
            errors.add(key)
        elif case.key in found:
            snapshots[key] = replace(found[case.key], case=sync.Case(key, case.exam))
        elif case.key != key:
            try:
                left = store.waiting(shared, sync.Case(key, case.exam), case, known)
            except (OSError, ValueError):
                errors.add(key)
            else:
                if left is not None:
                    snapshots[key] = left
    return snapshots, errors


def draft_outdated(shared: Path, record: Record) -> bool:
    """Whether the case's published draft still names an older prior result than the newest one."""
    known = store.listing(shared)
    case = store.resolve(shared, record.case, known)
    revision = known.revision("draft", case.key)
    return bool(revision) and store.read_record(
        shared, "draft", case, revision).prior_revision < known.priors.get(case.key, 0)


def stored_record(row, folder: Path | None = None) -> Record | None:
    """The local record of this order, whatever exam day it has."""
    key = sync.Case.identify(row.pid, row.acc, row.exam).key
    return _load((folder or store_dir()) / f"review-{key}.json")


def day_conflicts(rows, folder: Path | None = None) -> dict[str, exam_day.Problem]:
    """Orders among `rows` that this computer has with another exam day. Call after save_batch()."""
    out = {}
    for row in rows:
        case, record = sync.Case.identify(row.pid, row.acc, row.exam), stored_record(row, folder)
        problem = record and _local_problem(record, case.exam)
        if problem:
            out[case.key] = problem
    return out


def _local_problem(record: Record, exam: str) -> exam_day.Problem | None:
    days = {record.exam, *record.other_exams}
    if days == {exam}:
        return None
    return exam_day.Problem(exam, tuple((day, exam_day.IMPORTED) for day in sorted(days)))


def check(shared: Path, records: list[Record]):
    """What the shared folder says about the local records: (published prior studies, keys of orders with
    unreadable data, orders with a wrong exam day). An order in one of the last two is not in the first:
    it must not look finished or pending. The review list and the progress window both go by this."""
    snapshots, errors = scan(shared, records)
    problems = exam_day.problems(shared, [r.case for r in records])
    for r in records:
        local, found = _local_problem(r, r.exam), problems.get(r.case.key)
        if local:
            problems[r.case.key] = replace(found, known=found.known + local.known) if found else local
    differs = {key: problem for key, problem in problems.items() if problem.differs}
    errors = (errors | problems.keys()) - differs.keys()
    return {key: snap for key, snap in snapshots.items() if key not in problems}, errors, differs


def publish(record: Record, shared: Path, overwrite: bool = False,
            folder: Path | None = None, *, assistant: str = "",
            expected: sync.Snapshot | None = None) -> sync.Snapshot:
    """Publish a reviewed record to the shared folder and mark it published.

    Only the status changes locally: the stored record keeps the automatic
    result, whatever was edited in `record` before publishing.

    A replacement must use the exact snapshot shown to the reviewer. Once the PACS accession is
    linked to a RIS order, the result goes to that order: a correction may not get lost under a
    name nobody reads any more. Snapshots given and returned always carry the record's own case.
    """
    path = _path(folder or store_dir(), record)
    stored = _load(path)
    if stored is None or stored.created != record.created or stored.case != record.case:
        raise sync.Conflict("本機紀錄已更新，請重新整理並核對。")
    if problem := _local_problem(stored, stored.exam):
        exam_day.refuse(problem)
    result = record.result()
    exam_day.require(shared, record.case)  # also under the order that a link names
    case = store.resolve(shared, record.case)
    own = sync.read(shared, case)
    # Linked, but the order has no result yet: what waits under the PACS accession is what was shown.
    left = store.waiting(shared, record.case, case) if case != record.case and own.result is None else None
    shown = replace(left or own, case=record.case)
    base = expected or shown
    if base.case != record.case:
        raise sync.Conflict("核對的個案已改變，請重新載入。")
    if base.result is not None and not overwrite:
        raise Exists(base)
    if base != shown:
        raise sync.Conflict("已有更新，請重新載入並核對。")
    side = observed_side(stored, image_conflicts(load_all(folder)))
    replaced = tuple(store.version_in_use(shared, snap.case, snap.revision) for snap in (own, left) if snap)
    snapshot = sync.publish(shared, own, result, assistant=assistant)
    store.record_moved(shared, left, case)
    # Only now, and only for this revision: a refused publication leaves the evidence in use alone.
    # Until it is stored the physician simply gets no side.
    try:
        draft = store.bound_draft(shared, case, snapshot.revision)
    except ValueError:
        draft = 0
    sided = store.publish_side(shared, case, side, stored.stamp, prior=snapshot.revision, draft=draft,
                               replaced=replaced)
    snapshot = replace(snapshot, case=record.case)
    if store.resolve(shared, record.case) != case:
        raise sync.Conflict("發布期間這筆已對應到 RIS 檢單號，請重新整理、核對後再發布一次。")
    if _load(path) != stored:
        raise sync.Conflict("共用資料已發布。本機紀錄有更新，請重新整理。")
    if not sided:  # an earlier side may still count for this version, so it is not done yet
        raise ValueError("NAS 已發布，影像側別儲存失敗，請重新整理後再發布一次。")
    done = replace(stored, status="published", published=_now())
    try:
        save(done, folder)
    except OSError:
        raise ValueError("NAS 已發布，本機狀態儲存失敗，請重新整理核對。") from None
    return snapshot
