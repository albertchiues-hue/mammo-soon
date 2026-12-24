"""Assistant drafting session: follows the RIS row, no UI toolkit needed.

The view (assistant_window) calls on_reading() with each stable RIS reading.
The matching local prior_review.Record opens automatically. Without one, a
blank manual draft opens, clearly marked 尚未查詢. Unsaved edits stay with
their own case: when RIS moves on, the switch waits until the assistant saves
locally or discards, and completing is blocked meanwhile. Offline, editing
continues but nothing is written to RIS.

Whatever turns out newer than what the case was opened with (a version from
another computer, another PACS batch, a PACS accession that RIS now gives or no
longer gives) is loaded at once when nothing was edited. Next to edits it waits
in Work.newer, unused: the assistant either takes it (discard) or, after seeing
the difference, keeps the edits (keep_edits). Until then nothing is published,
and edits saved on this PC keep the old basis they were made on, by number and by
content: only edits on exactly what is there now may be published. A different
result that still waits under the PACS accession is put next to the order's own
one in the same way. When the shared folder does not answer, the comparison is
owed (Work.due): recheck() and completing make up for it first, and until then
no earlier answer about a difference counts.

One accession has one exam day. When RIS, this PC or the shared folder knows
another one, the case does not open (see exam_day).

The assistant side offers no formal save, send or sign-off: completing only
publishes the shared draft, and RIS temp-save stays manual by default. When it
is automatic, one checked temp-save runs off the UI thread between
begin_stage() and finish_stage(); nothing else may change the case meanwhile.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import exam_day
from . import handoff_pipeline as pipeline
from . import handoff_role
from . import handoff_status
from . import handoff_store as store
from . import prior_review as review
from . import prior_sync as sync
from .prior_comparison import SIDE_NAMES, comparison_block, imaged_side
from .prior_review import counted_side, observed_side  # noqa: F401  (counted_side: the proven part of it)
from .ris_follow import Reading, Target, match, unproven

UNQUERIED = "尚未查詢"
STAGING = "RIS 暫存進行中，請稍候，勿操作 RIS。"
RELOADED = "本機 PACS 查詢結果已更新，請重新核對舊片資料及側別後再操作。"
CONFLICT = "版本衝突：其他電腦已更新這筆，請重新核對後再按完成。"
PAIR_ADDED = "RIS 已提供 PACS 單號對照。"
PAIR_LOST = "RIS 已不再提供 PACS 單號對照，原先依 PACS 單號取得的資料及影像側別不再採用。"
SAVED_OLD = "本機儲存的修改是依較舊的資料所做。"
APART = "PACS 單號另有一份不同的舊片資料。"
CHOOSE = "有較新的資料尚未核對：請按「放棄修改」改用新資料，或核對差異後按「保留我的修改」。"
OWED = "資料尚未重新核對：請按「重新核對」，共用資料夾恢復後會列出差異。"
SAME_NOW = "已重新核對，資料沒有變動，可按完成備稿。"
CHANGED = "確認期間個案或備稿已改變，未執行，請重新核對。"
LOCAL_LIMIT = 256 * 1024


def local_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "MammoSoonRisBridge" / "handoff-local"


@dataclass
class Work:
    target: Target
    record: review.Record          # editable copy; a blank one for a manual draft
    unqueried: bool                # manual draft without any PACS lookup or NAS result
    reference: store.Reference = field(default_factory=store.Reference)
    snapshot: sync.Snapshot | None = None   # prior_sync base the edits were made on
    draft_base: int = 0                     # newest draft revision when loaded
    source: str = "review"
    dirty: bool = False
    nas_error: str = ""
    drafted: store.Reference | None = None  # the reference fields of the newest draft when loaded
    imaged: str = ""                        # what PACS showed of this examination, see observed_side()
    origin: tuple | None = None             # evidence of the local PACS record it was opened from
    alias_base: sync.Snapshot | None = None  # result read under the PACS accession
    stored: bool = False                    # holds edits kept on this PC, not published yet
    newer: Work | None = None               # the case as it would open now, waiting for a decision
    newer_why: str = ""
    apart: bool = False                     # as `newer`: the other result, under the PACS accession
    basis: dict | None = None               # what the edits were made on while that is not settled
    due: tuple[Target, str] | None = None   # a comparison that is still owed: (RIS order now, why)

    @property
    def case(self) -> sync.Case:
        return self.target.case

    @property
    def edited(self) -> bool:
        return self.dirty or self.stored

    @property
    def batch(self) -> str:
        """The PACS batch this case relies on, "" without one. This PC's own clock."""
        return self.origin[3] if self.origin else ""

    @property
    def stamp(self) -> str:
        """When the images were seen by the shared folder's clock, which other computers can compare."""
        return self.origin[-1] if self.origin else ""

    @property
    def latest(self) -> Target:
        """The order as RIS gave it last, whatever the edits on screen are still based on."""
        return self.due[0] if self.due else (self.newer or self).target

    def bases(self) -> dict:
        """What the edits were made on, as kept with them on this PC. Not what was loaded since."""
        return self.basis or self.loaded()

    def loaded(self, alias: bool = True) -> dict:
        """The sources of this case: their revisions and a fingerprint of what they said.

        Revisions count per accession, so only the content tells two sources apart. A shared folder
        without an answer looks like an empty one here, nas_error is what keeps them apart.
        """
        borrowed = self.alias_base if alias else None
        said = [asdict(item) if item else None for item in (
            self.snapshot and self.snapshot.result, self.drafted, borrowed and borrowed.result)]
        data = json.dumps([*said, repr(self.origin), self.imaged], sort_keys=True, ensure_ascii=False)
        return {"prior_base": self.snapshot.revision if self.snapshot else 0, "draft_base": self.draft_base,
                "alias_base": borrowed.revision if borrowed else 0, "batch": self.batch,
                "seen": hashlib.sha256(data.encode("utf-8")).hexdigest()}

    def summary(self) -> tuple[str, ...]:
        """Everything that would be published, in words, to compare two versions of one case."""
        record = self.record
        priors = "、".join(" ".join(filter(None, (taken, source, report, grade and f"BI-RADS {grade}")))
                          for taken, source, report, grade in self.rows())
        sides = [title + "、".join(labels[v] for v in values) for title, values, labels in (
            ("腫塊 ", record.masses, sync.SITES), ("手術 ", record.surgery, sync.SIDES),
            ("手術位置 ", tuple(s for s in record.sites if s[0] in record.surgery), sync.SITES),
            ("全乳切除 ", record.mastectomy, sync.SIDES)) if values]
        return (f"舊片：{UNQUERIED if self.unqueried else sync.STATES[record.state]}" + (f" {priors}" if priors else ""),
                f"病史：{'；'.join(sides) or '無'}", f"參考欄：{'；'.join(self.reference.lines()) or '無'}")

    def content(self) -> tuple:
        """Exactly what would be published, to tell whether two versions really are the same."""
        try:
            result = self.result()
        except ValueError as exc:
            result = str(exc), asdict(self.record)
        return result, self.reference

    def result(self) -> sync.Result:
        if self.unqueried:
            raise ValueError("尚未查詢：請人工核對舊片後補登，或選擇首篩／無舊片。")
        if self.record.state == "failed":
            raise ValueError("查詢失敗須人工補核，請補登舊片或選擇首篩／無舊片。")
        return self.record.result()

    def rows(self) -> list[tuple[str, str, str, str]]:
        """(date, source, report status, BI-RADS) newest first, for display."""
        return [(p.taken, sync.SOURCES[p.source], sync.REPORTS[p.report], p.grade or "")
                for p in sorted(self.record.priors, key=lambda p: p.taken, reverse=True)]


def _work_path(folder: Path, case: sync.Case) -> Path:
    return folder / f"work-{case.key}.json"


def save_work(work: Work, folder: Path | None = None) -> None:
    folder = folder or local_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target = {"pid": work.target.pid, "acc": work.target.acc, "exam": work.target.exam}
    doc = {"target": target, "record": asdict(work.record), "unqueried": work.unqueried,
           "reference": asdict(work.reference), "source": work.source, **work.bases()}
    data = json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8")
    if len(data) > LOCAL_LIMIT:
        raise ValueError("此筆資料超過本機儲存上限。")
    sync._publish(_work_path(folder, work.case), data, replace=True)


def load_work(target: Target, folder: Path | None = None) -> dict | None:
    path = _work_path(folder or local_dir(), target.case)
    try:
        if path.stat().st_size > LOCAL_LIMIT:
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
        if Target(**doc["target"]) != target:
            return None
        raw = doc["record"]
        raw["priors"] = [review.Item(**p) for p in raw.get("priors", [])]
        raw["images"] = None
        for name in ("sites", "masses", "surgery", "mastectomy"):
            raw[name] = tuple(raw.get(name, ()))
        doc["record"] = review.Record(**raw)
        doc["reference"] = store.Reference(**doc["reference"])
        return doc
    except (OSError, ValueError, TypeError, KeyError):
        return None


def saved_day(case: sync.Case, folder: Path | None = None) -> str:
    """The exam day of the edits kept on this PC for this accession, "" without any."""
    path = _work_path(folder or local_dir(), case)
    try:
        if path.stat().st_size > LOCAL_LIMIT:
            return ""
        return sync.day(json.loads(path.read_text(encoding="utf-8"))["target"]["exam"])
    except (OSError, ValueError, TypeError, KeyError):
        return ""


def drop_work(case: sync.Case, folder: Path | None = None) -> None:
    _work_path(folder or local_dir(), case).unlink(missing_ok=True)


class AssistantSession:
    def __init__(self, shared: Callable[[], Path | None], records: Callable[[], list[review.Record]],
                 *, local: Path | None = None, role: Callable[[], str] = handoff_role.role,
                 review_folder: Path | None = None):
        self.shared = shared
        self.records = records
        self.local = local
        self.role = role
        self.review_folder = review_folder
        self.work: Work | None = None
        self.pending: Target | None = None
        self.online = False
        self.message = "等待 RIS 開啟檢單…"
        self.published: store.Published | None = None
        self.staging = False                    # one RIS temp-save is running
        self.ris_state: tuple[str, str] = ("", "")  # handoff_status (state, note) of the open case
        self.can_retry = False                  # known not executed: one manual retry is possible
        self.days: dict[str, str] = {}          # exam day RIS gave for each accession so far

    # ---------------------------------------------------------------- follow RIS

    def on_reading(self, reading: Reading) -> None:
        if self.staging:
            return  # the case stays put until the temp-save has its answer
        if reading.offline:
            self.online = False
            self.message = reading.message
            return
        self.online = True
        if not reading.ok:
            self.message = reading.message
            return
        target = reading.target
        if self.work and self.work.target == target:
            self.pending = None
            if target.image != self.work.latest.image:
                self._look_again(PAIR_ADDED if target.image else PAIR_LOST, target)
            return
        if self.work and self.work.dirty:
            self.pending = target
            other_day = self.work.case.key == target.case.key
            self.message = (f"{exam_day.DAY_CLASH if other_day else 'RIS 已換到其他檢單。'}"
                            f"{self.work.target.pid} 的修改仍保留在原案，"
                            "請先「儲存本機」或「放棄修改」，切換期間不能完成備稿。")
            return
        self.open(target)

    @staticmethod
    def _same_basis(work: Work, fresh: Work) -> bool:
        """Whether the edits rest on exactly what is there now. Every shortcut past the question
        what changed goes through here: the basis kept with the edits counts, not what happens to
        be loaded next to them."""
        return work.newer is None and fresh.newer is None and work.bases() == fresh.loaded()

    def _look_again(self, why: str, target: Target | None = None) -> None:
        """Something the open case relies on changed: show the case as it is now.

        Edits stay on screen and keep their old basis until the assistant has compared the two.
        When there is nothing to compare with now, the comparison stays owed.
        """
        work = self.work
        target = target or work.latest
        if not work.edited:
            self.open(target)
            self.message = why + self.message
            return
        fresh, _published, note = self._load(target)
        if fresh is None or fresh.nas_error:
            work.due = target, why
            self.message = why + (note if fresh is None else fresh.nas_error) + "修改仍保留。" + OWED
            return
        work.due = None
        if why in (PAIR_ADDED, PAIR_LOST) and self._same_basis(work, fresh):  # nothing depended on the pair
            self._rebase(work, fresh)
            return
        work.newer, work.newer_why = fresh, why
        self.message = why + "修改仍保留，尚未採用新資料。" + CHOOSE + note + "".join(
            f"\n{line}" for line in self.difference())

    @staticmethod
    def _rebase(work: Work, fresh: Work) -> None:
        for name in ("target", "snapshot", "draft_base", "drafted", "alias_base", "origin", "imaged"):
            setattr(work, name, getattr(fresh, name))
        work.nas_error, work.newer, work.newer_why, work.basis, work.due = "", None, "", None, None

    def difference(self) -> list[str]:
        """What the newer data says and what is on screen, line by line where they differ."""
        work = self.work
        if work is None or work.newer is None:
            return []
        lines, newer = [], work.newer
        while newer is not None:
            title = "PACS 單號下的資料" if newer.apart else "新資料"
            found = [f"{title}　{new}\n目前修改　{mine}"
                     for new, mine in zip(newer.summary(), work.summary()) if new != mine]
            if not found:
                found = [f"{title}的內容相同，僅版本或查詢批次不同。" if newer.content() == work.content()
                         else f"{title}與目前修改另有差異，請放棄修改後逐欄核對。"]
            lines += found
            if newer.imaged != work.imaged:
                old, now = (SIDE_NAMES.get(side, "無法證實") for side in (work.imaged, newer.imaged))
                lines.append(f"本次影像側別　{old} → {now}（依最新 PACS 證據，不受保留修改影響）")
            newer = newer.newer
        return lines

    def keep_edits(self, expected: Work | None = None) -> None:
        """The assistant compared both and keeps the edits: from now on they are based on the newer data.

        `expected` is the newer data that was shown, in case more arrived while the question was open.
        The side of the images is evidence, not an edit: it always comes from the newer data.
        """
        work = self.work
        if self.staging:
            raise ValueError(STAGING)
        if work is None or work.newer is None or work.due or (expected is not None and expected is not work.newer):
            raise ValueError(CHANGED)
        self._rebase(work, work.newer)
        work.dirty = True
        self.message = "已核對差異並保留目前的修改，可按完成備稿。"

    def recheck(self) -> None:
        """Make the comparison that is still owed. Its answer is new: nothing decided before counts."""
        if self.staging:
            raise ValueError(STAGING)
        if self.work is None or not self.work.due:
            raise ValueError(CHANGED)
        self._look_again(self.work.due[1])
        if self.work is not None and not self.work.due and self.work.newer is None:
            self.message = SAME_NOW

    def _local(self, target: Target) -> tuple[review.Record | None, str, str, str]:
        """(the one local PACS record of this order, its observed side, why it stops, a hint)."""
        records = self.records()
        record, reason = match(records, target)
        if record is None:
            hint = ("本機另有 PACS 單號的查詢結果，但 RIS 未提供對照，未採用，請人工核對。"
                    if not reason and unproven(records, target) else "")
            return None, "", reason, hint
        return record, observed_side(record, review.image_conflicts(records)), "", ""

    def _catch_up(self, work: Work) -> bool:
        """For a case opened without the shared folder: whether it holds just what the edits rest on."""
        fresh, _published, _note = self._load(work.target)
        if fresh is None or fresh.nas_error or not self._same_basis(work, fresh):
            return False
        self._rebase(work, fresh)
        return True

    def _origin_changed(self) -> bool:
        """Whether the local PACS record is another one than the case was opened with."""
        record, imaged, reason, _hint = self._local(self.work.target)
        if reason:  # e.g. imported with another exam day since: the case could not be opened any more
            return True
        return (record.evidence if record is not None else None, imaged) != (self.work.origin, self.work.imaged)

    def _load(self, target: Target) -> tuple[Work | None, store.Published | None, str]:
        """(the case from its current sources without any local edits, its draft, a note).

        None, with the reason as the note, when the case may not be opened at all.
        """
        if self.days.get(target.case.key, target.exam) != target.exam or (
                saved_day(target.case, self.local) not in ("", target.exam)):
            return None, None, exam_day.DAY_CLASH
        record, imaged, reason, hint = self._local(target)
        if reason:
            return None, None, reason
        origin = record.evidence if record is not None else None
        # The RIS export may give the order's PACS accession. From here on it has the RIS one.
        if record is not None and record.acc != target.acc:
            record = replace(record, acc=target.acc)
        snapshot, alias_base, draft, nas_error, note = None, None, None, "", ""
        known = None  # the published prior result to start from
        folder = self.shared()
        if folder:
            try:
                known_files = store.listing(folder)
                exam_day.require(folder, target.case, target.alias, known=known_files)
                if target.case.key in known_files.links:
                    return None, None, store.LINK_CLASH
                snapshot = sync.read(folder, target.case)
                known = snapshot if snapshot.result else None
                draft = store.read_draft(folder, target.case)
                known, alias_base, note = self._published_result(folder, target, snapshot)
                if draft is not None and snapshot.revision > draft.prior.revision:
                    note += "舊片資料另有新版，請核對並重新完成備稿。"
            except exam_day.ExamChanged as exc:
                return None, None, str(exc)
            except (OSError, ValueError) as exc:
                nas_error = "共用資料夾無法讀取，完成前請確認連線。" if isinstance(exc, OSError) else str(exc)
        else:
            nas_error = "未設定共用資料夾。"
        if record is not None:
            work = Work(target, record.for_review(known), False, snapshot=snapshot, imaged=imaged, origin=origin)
        elif known:
            blank = review.Record(target.pid, target.acc, target.exam, "first")
            work = Work(target, blank.for_review(known), False, snapshot=snapshot, source="manual")
        else:
            blank = review.Record(target.pid, target.acc, target.exam, "none")
            work = Work(target, blank, True, snapshot=snapshot, source="manual")
        if draft is not None:
            work.reference = work.drafted = draft.draft.reference
            work.draft_base = draft.draft.revision
        work.nas_error, work.alias_base = nas_error, alias_base
        if alias_base is not None and known is snapshot and alias_base.result != known.result:
            # Two results for one order: neither may replace the other without being looked at.
            other = replace(alias_base, case=target.case)
            source = record or review.Record(target.pid, target.acc, target.exam, "first")
            work.newer, work.newer_why = replace(work, record=source.for_review(other), apart=True), APART
            work.basis = work.loaded(alias=False)
            note += APART + CHOOSE
        return work, draft, hint + note

    def open(self, target: Target) -> None:
        self.pending = None
        self.ris_state, self.can_retry = ("", ""), False
        fresh, self.published, note = self._load(target)
        self.work = work = fresh
        if work is None:
            self.message = note
            return
        self.days[target.case.key] = target.exam
        saved = load_work(target, self.local)
        if saved:
            work = self.work = replace(fresh, record=saved["record"], unqueried=saved["unqueried"],
                                       reference=saved["reference"], source=saved["source"], stored=True)
            basis = {name: saved.get(name) for name in fresh.loaded()}
            if basis == fresh.loaded():  # the assistant has already compared them with all of this
                work.newer, work.newer_why, work.basis = None, "", None
                note = note.replace(APART + CHOOSE, "")
            elif basis != fresh.bases():
                # Not this case's present data: nobody has compared the two yet. Until somebody has,
                # the edits keep the basis they were made on, also when they are saved again.
                work.basis = basis
                if not fresh.nas_error:
                    work.newer, work.newer_why = fresh, SAVED_OLD
                    note = note.replace(APART + CHOOSE, "") + SAVED_OLD + CHOOSE
        if work.newer is not None:
            note += "".join(f"\n{line}" for line in self.difference())
        self.refresh_ris_state()
        if work.unqueried:
            self.message = f"{UNQUERIED}：本機沒有這張檢單的舊片查詢，請人工核對後填寫（可完成無舊片）。"
        else:
            self.message = "已載入本機儲存的修改。" if saved else "已選取 RIS 目前檢單。"
        self.message += work.nas_error + note

    @staticmethod
    def _published_result(folder: Path, target: Target, snapshot: sync.Snapshot):
        """(snapshot to start from or None, what waits under the PACS accession or None, note)."""
        own = snapshot if snapshot.result else None
        other = store.waiting(folder, target.alias, target.case) if target.alias else None
        if own is None and other is not None:
            return replace(other, case=target.case), other, "舊片資料原以 PACS 單號發布，完成備稿後改用 RIS 檢單號。"
        return own, other, ""

    # ---------------------------------------------------------------- edits

    def _edited(self) -> Work:
        if self.work is None:
            raise ValueError("目前沒有個案。")
        if self.staging:
            raise ValueError(STAGING)
        self.work.dirty = True
        return self.work

    def set_state(self, state: str) -> None:
        if state not in ("first", "none"):
            raise ValueError("請選擇首篩或無舊片，或補登舊片日期。")
        work = self._edited()
        work.record = replace(work.record, state=state, priors=[])
        work.unqueried = False

    def add_prior(self, taken: str, label: str) -> None:
        work = self._edited()
        record = replace(work.record, priors=list(work.record.priors))
        record.insert(taken, label)
        work.record, work.unqueried = record, False

    def remove_prior(self, taken: str) -> None:
        work = self._edited()
        priors = [p for p in work.record.priors if p.taken != taken]
        state = work.record.state if priors else "first"
        work.record = replace(work.record, priors=priors, state=state)

    def set_grade(self, taken: str, grade: str) -> None:
        work = self._edited()
        priors = [replace(p, grade=grade, report="reported") if p.taken == taken else p
                  for p in work.record.priors]
        candidate = replace(work.record, priors=priors)
        candidate.result()
        work.record = candidate

    def set_reference(self, **values: str) -> None:
        work = self._edited()
        reference = store.Reference.clean(**{**asdict(work.reference), **values})
        reference.check(work.target.pid, work.target.acc)
        work.reference = reference

    def set_sides(self, *, masses=None, surgery=None, mastectomy=None) -> None:
        work = self._edited()
        record = replace(work.record,
                         masses=tuple(masses) if masses is not None else work.record.masses,
                         surgery=tuple(surgery) if surgery is not None else work.record.surgery,
                         mastectomy=tuple(mastectomy) if mastectomy is not None else work.record.mastectomy)
        sync.Result("first", masses=record.masses, surgery=record.surgery,
                    mastectomy=record.mastectomy).validate(work.case)
        work.record = record

    # ---------------------------------------------------------------- leave a case

    def save_local(self) -> None:
        if self.work is None or self.staging:
            return
        save_work(self.work, self.local)
        self.work.dirty, self.work.stored = False, True
        self.message = "已儲存於本機（尚未完成備稿）。"
        if self.pending:
            self.open(self.pending)

    def discard(self) -> None:
        if self.work is None or self.staging:
            return
        work = self.work
        target = self.pending or work.latest
        drop_work(work.case, self.local)
        if self.pending is None and work.due is None and work.newer is not None and work.newer.apart:
            # Reopening would only show the order's own result again: this is the choice for the other.
            self.work = work.newer
            self.work.apart, self.work.basis, self.work.dirty = False, None, True
            self.message = "已改用 PACS 單號下的舊片資料，請核對後按完成備稿。"
            return
        self.work = None
        self.open(target)

    # ---------------------------------------------------------------- complete

    def blocked(self) -> str:
        if self.role() != "assistant":
            return "此電腦未設定為助理端，請先在設定選擇角色。"
        if self.staging:
            return STAGING
        if self.pending is not None:
            return "RIS 已換到其他檢單，請先儲存本機或放棄修改。"
        if self.work is None:
            return "目前沒有個案。"
        if not self.shared():
            return "未設定共用資料夾。"
        if self.work.due:
            return ""  # completing compares first, whatever was still to be decided before
        if self.work.newer is not None:
            return CHOOSE
        try:
            self.work.result()
        except ValueError as exc:
            return str(exc)
        return ""

    def complete(self, assistant: str) -> store.Published:
        reason = self.blocked()
        if reason:
            raise ValueError(reason)
        work, folder = self.work, self.shared()
        if work.due:  # something changed while the shared folder could not be read
            self._look_again(work.due[1])
            if self.work is not work or work.due or work.newer:
                raise sync.Conflict(self.message)
            reason = self.blocked()
            if reason:
                raise ValueError(reason)
        if self._origin_changed():
            self._look_again(RELOADED)
            raise sync.Conflict(RELOADED)
        if (work.nas_error or work.basis is not None) and not self._catch_up(work):
            # The last gate before publishing: nobody has compared the edits with what is there now.
            self._look_again("修改尚未與目前的共用資料核對。")
            raise sync.Conflict(self.message)
        prepared = pipeline.prepare(work.target, work.result(), work.reference, work.source)
        base = work.snapshot if work.snapshot is not None else sync.Snapshot(work.case)
        try:
            published = pipeline.publish(folder, prepared, prior_base=base, draft_base=work.draft_base,
                                         assistant=assistant, alias_base=work.alias_base,
                                         imaged=work.imaged if work.origin is not None else None,
                                         batch=work.stamp)
        except exam_day.ExamChanged as exc:
            self.message = str(exc)  # no newer version to compare with: a person has to look into it
            raise
        except sync.Conflict:
            # Show the newest version. Older content may only replace it after an explicit choice.
            self._look_again(CONFLICT)
            raise
        self.published = published
        work.snapshot, work.draft_base = published.prior, published.draft.revision
        work.drafted = published.draft.reference
        self._handed_over(folder, work)
        work.dirty = work.stored = False
        drop_work(work.case, self.local)
        self._mark_local_published(work)
        note = ""
        try:
            receipts = store.receipts(folder, work.case)
        except (OSError, ValueError):
            receipts = []
        saved = [r for r in receipts if r.state == "saved" and r.draft_revision < published.draft.revision]
        unclear = handoff_status.unsettled(receipts)
        if unclear:  # another computer may be writing right now: it stops, or its result shows here
            note = unclear + "，本次只更新共用資料。"
        elif saved:
            note = (f"RIS 已暫存第 {saved[-1].draft_revision} 版，本次為第 {published.draft.revision} 版："
                    "只更新共用資料並標示差異，不自動再寫 RIS，請人工處理。")
        if work.imaged == "?":
            note = "本次影像側別無法判定，醫師端不會預填側別。" + note
        elif work.imaged and work.imaged != imaged_side(published.prior):
            note = "本次影像側別與備稿不符，請核對全乳切除欄；醫師端不會預填側別。" + note
        elif work.origin is not None and not self._side_stored(folder, published):
            note = "共用資料夾未採用本機的影像側別（寫入失敗，或另有較新的批次），醫師端可能不預填側別。" + note
        self.message = f"已完成備稿第 {published.draft.revision} 版。" + note
        self.refresh_ris_state()
        return published

    @staticmethod
    def _handed_over(folder: Path, work: Work) -> None:
        """What waited under the PACS accession is part of this draft now, so it is no source any more.

        When something else waits there meanwhile, the old one stays named and completing again stops.
        """
        if work.alias_base is None:
            return
        try:
            if work.target.alias and store.waiting(folder, work.target.alias, work.case) is None:
                work.alias_base = None
        except (OSError, ValueError):
            pass

    def _side_stored(self, folder: Path, published: store.Published) -> bool:
        try:
            images = store.side_evidence(folder, published.case, published.prior.revision, published.draft.revision)
        except (OSError, ValueError):
            return False
        return images.bound and images.side == self.work.imaged

    def _mark_local_published(self, work: Work) -> None:
        """Only the very record that was checked, never a newer batch nobody has looked at."""
        if work.origin is None:
            return
        try:
            for record in review.load_all(self.review_folder):
                if record.evidence == work.origin and record.status != "published":
                    review.save(replace(record, status="published",
                                        published=datetime.now().isoformat(timespec="microseconds")),
                                self.review_folder)
        except (OSError, ValueError):
            pass

    # ---------------------------------------------------------------- RIS temp save

    def comparison_text(self) -> str:
        """Only the checked comparison, for a manual paste into RIS. Never the reference fields."""
        if self.published is None:
            return ""
        return comparison_block(self.published.result)

    def refresh_ris_state(self) -> None:
        """Re-read this case's RIS state from the shared receipts, never from RIS."""
        self.ris_state, self.can_retry = ("", ""), False
        folder = self.shared()
        if self.published is None or not folder:
            return
        try:
            alias = self._alias()
            case = handoff_status.case_state(folder, self.published.case, alias=alias)
            self.ris_state = case.state, case.note
            if case.draft_revision > self.published.draft.revision:
                self.ris_state = handoff_status.CHECK, f"共用備稿已更新為第 {case.draft_revision} 版，請重新開啟這張檢單"
            self.can_retry = bool(pipeline.blocked(folder, self.published, alias=alias)
                                  and not pipeline.blocked(folder, self.published, retry=True, alias=alias)
                                  and self.matches_published())
        except (OSError, ValueError):
            self.ris_state = handoff_status.CHECK, "協作檔無法讀取，請核對"

    def _alias(self) -> sync.Case | None:
        """The PACS accession RIS gave for the published case, None without one."""
        same = self.work is not None and self.published is not None and self.work.case == self.published.case
        return self.work.latest.alias if same else None

    def matches_published(self) -> bool:
        """Whether the case on screen is exactly the published draft."""
        if self.work is None or self.published is None or self.work.case != self.published.case:
            return False
        try:
            return (store.fingerprint(self.work.result(), self.work.reference)
                    == self.published.draft.fingerprint)
        except ValueError:
            return False

    def token(self) -> tuple | None:
        """What a confirmation dialog is about. The case may change while the dialog is open."""
        if self.work is None or self.published is None:
            return None
        return self.work.target, self.published.draft.revision, self.published.draft.fingerprint

    def begin_stage(self, port=None, *, auto: bool = False, retry: bool = False,
                    expected: tuple | None = None) -> pipeline.Outcome | Callable[[], pipeline.Outcome]:
        """The refusal, or a job over fixed inputs that may run on another thread.

        Every job must be followed by finish_stage() with its outcome.
        """
        if self.staging:
            return pipeline.Outcome("refused", STAGING)
        if self.role() != "assistant":
            return pipeline.Outcome("refused", "此電腦未設定為助理端，不會寫入 RIS。")
        if not self.online:
            return pipeline.Outcome("refused", "RIS 未連線：可離線編輯，禁止寫入 RIS。")
        if expected is not None and expected != self.token():
            return pipeline.Outcome("refused", CHANGED)
        if self.work is not None and (self.work.newer is not None or self.work.due):
            return pipeline.Outcome("refused", OWED if self.work.due else CHOOSE)
        if self.published is None or self.work is None or self.work.dirty or self.pending:
            return pipeline.Outcome("refused", "請先完成備稿，且沒有未完成的修改或切換。")
        if not self.matches_published():
            return pipeline.Outcome("refused", "畫面內容與已發布的備稿不同，請核對後重新完成備稿。")
        folder = self.shared()
        if not folder:
            return pipeline.Outcome("refused", "未設定共用資料夾。")
        if self._origin_changed():  # another batch ran while this case was open
            self.open(self.work.target)
            return pipeline.Outcome("refused", RELOADED)
        published, target, imaged = self.published, self.work.target, self.work.imaged
        self.staging = True

        def job() -> pipeline.Outcome:
            try:
                return pipeline.verify_and_stage(folder, published, target, port, auto=auto, retry=retry,
                                                 imaged=imaged)
            except Exception:
                return pipeline.Outcome("unknown", "結果待確認：請回查原單，勿自動重試。")

        return job

    def finish_stage(self, outcome: pipeline.Outcome) -> pipeline.Outcome:
        self.staging = False
        self.refresh_ris_state()
        return outcome

    def stage(self, port=None, *, auto: bool = False, retry: bool = False) -> pipeline.Outcome:
        """begin_stage, the job and finish_stage in one blocking call."""
        job = self.begin_stage(port, auto=auto, retry=retry)
        return job if isinstance(job, pipeline.Outcome) else self.finish_stage(job())

    def mark_saved(self, expected: tuple | None = None) -> pipeline.Outcome:
        if expected is not None and expected != self.token():
            return pipeline.Outcome("refused", CHANGED)
        if self.published is None:
            return pipeline.Outcome("refused", "尚未完成備稿。")
        if self.staging:
            return pipeline.Outcome("refused", STAGING)
        outcome = pipeline.mark_manual_saved(self.shared(), self.published, self._alias())
        self.refresh_ris_state()
        return outcome
