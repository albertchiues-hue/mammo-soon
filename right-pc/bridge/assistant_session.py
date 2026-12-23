"""Assistant drafting session: follows the RIS row, no UI toolkit needed.

The view (assistant_window) calls on_reading() with each stable RIS reading.
The matching local prior_review.Record opens automatically. Without one, a
blank manual draft opens, clearly marked 尚未查詢. Unsaved edits stay with
their own case: when RIS moves on, the switch waits until the assistant saves
locally or discards, and completing is blocked meanwhile. Offline, editing
continues but nothing is written to RIS.

The assistant side offers no formal save, send or sign-off: completing only
publishes the shared draft, and RIS temp-save stays manual by default. When it
is automatic, one checked temp-save runs off the UI thread between
begin_stage() and finish_stage(); nothing else may change the case meanwhile.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import handoff_pipeline as pipeline
from . import handoff_role
from . import handoff_status
from . import handoff_store as store
from . import prior_review as review
from . import prior_sync as sync
from .prior_comparison import comparison_block
from .prior_images import Images
from .ris_follow import Reading, Target, match, same

UNQUERIED = "尚未查詢"
STAGING = "RIS 暫存進行中，請稍候，勿操作 RIS。"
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
    imaged: str = ""                        # side counted in this examination's own images

    @property
    def case(self) -> sync.Case:
        return self.target.case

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


def counted_side(record: review.Record) -> str:
    """B, R or L from the PACS image counts of exactly this examination, or "" without proof."""
    images = record.images
    if (not isinstance(images, Images) or not record.study_key or not images.day or images.unknown
            or not record.matches(images)):
        return ""
    if images.both or (images.right and images.left):
        return "B"
    return "R" if images.right else "L" if images.left else ""


def _work_path(folder: Path, case: sync.Case) -> Path:
    return folder / f"work-{case.key}.json"


def save_work(work: Work, folder: Path | None = None) -> None:
    folder = folder or local_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target = {"pid": work.target.pid, "acc": work.target.acc, "exam": work.target.exam}
    doc = {"target": target, "record": asdict(work.record), "unqueried": work.unqueried,
           "reference": asdict(work.reference), "draft_base": work.draft_base,
           "prior_base": work.snapshot.revision if work.snapshot else 0, "source": work.source}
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
            if target.image:
                self.work.target = target
            self.pending = None
            return
        if self.work and self.work.dirty:
            self.pending = target
            self.message = (f"RIS 已換到其他檢單。{self.work.target.pid} 的修改仍保留在原案，"
                            "請先「儲存本機」或「放棄修改」，切換期間不能完成備稿。")
            return
        self.open(target)

    def open(self, target: Target) -> None:
        self.pending = None
        self.published = None
        self.ris_state, self.can_retry = ("", ""), False
        record, reason = match(self.records(), target)
        if reason:
            self.work = None
            self.message = reason
            return
        # The RIS export may give the order's PACS accession. From here on it has the RIS one.
        imaged = counted_side(record) if record is not None else ""
        if record is not None and record.acc != target.acc:
            record = replace(record, acc=target.acc)
        snapshot, draft, nas_error, note = None, None, "", ""
        known = None  # the published prior result to start from
        folder = self.shared()
        if folder:
            try:
                snapshot = sync.read(folder, target.case)
                known = snapshot if snapshot.result else None
                draft = store.read_draft(folder, target.case)
                known, note = self._published_result(folder, target, snapshot)
            except (OSError, ValueError) as exc:
                nas_error = "共用資料夾無法讀取，完成前請確認連線。" if isinstance(exc, OSError) else str(exc)
        else:
            nas_error = "未設定共用資料夾。"
        if record is not None:
            work = Work(target, record.for_review(known), False, snapshot=snapshot, imaged=imaged)
        elif known:
            blank = review.Record(target.pid, target.acc, target.exam, "first")
            work = Work(target, blank.for_review(known), False, snapshot=snapshot, source="manual")
        else:
            blank = review.Record(target.pid, target.acc, target.exam, "none")
            work = Work(target, blank, True, snapshot=snapshot, source="manual")
        if draft is not None:
            work.reference = draft.draft.reference
            work.draft_base = draft.draft.revision
            self.published = draft
        work.nas_error = nas_error
        saved = load_work(target, self.local)
        if saved:
            work.record, work.unqueried = saved["record"], saved["unqueried"]
            work.reference, work.source = saved["reference"], saved["source"]
        self.work = work
        self.refresh_ris_state()
        if work.unqueried:
            self.message = f"{UNQUERIED}：本機沒有這張檢單的舊片查詢，請人工核對後填寫（可完成無舊片）。"
        else:
            self.message = "已載入本機儲存的修改。" if saved else "已選取 RIS 目前檢單。"
        self.message += note + nas_error

    @staticmethod
    def _published_result(folder: Path, target: Target, snapshot: sync.Snapshot):
        """(snapshot to start from or None, note): a result may still sit under the PACS accession."""
        other = sync.read(folder, target.alias) if target.alias else None
        if other is None or other.result is None:
            return (snapshot if snapshot.result else None), ""
        if snapshot.result is None:
            return replace(other, case=target.case), "舊片資料原以 PACS 單號發布，完成備稿後改用 RIS 檢單號。"
        if other.result != snapshot.result and store.resolve(folder, target.alias) == target.alias:
            return snapshot, "PACS 單號另有一份不同的舊片資料，請核對。"
        return snapshot, ""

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
        self.work.dirty = False
        self.message = "已儲存於本機（尚未完成備稿）。"
        if self.pending:
            self.open(self.pending)

    def discard(self) -> None:
        if self.work is None or self.staging:
            return
        target = self.pending or self.work.target
        drop_work(self.work.case, self.local)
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
        prepared = pipeline.prepare(work.target, work.result(), work.reference, work.source)
        base = work.snapshot if work.snapshot is not None else sync.Snapshot(work.case)
        try:
            published = pipeline.publish(folder, prepared, prior_base=base, draft_base=work.draft_base,
                                         assistant=assistant)
        except sync.Conflict:
            # Reload the newest versions, keep the edits, and require a fresh check.
            try:
                work.snapshot = sync.read(folder, work.case)
                newest = store.read_draft(folder, work.case)
                work.draft_base = newest.draft.revision if newest else 0
            except (OSError, ValueError):
                pass
            self.message = "版本衝突：其他電腦已更新這筆，已重新載入最新版本，請重新核對後再按完成。"
            raise
        self.published = published
        work.snapshot, work.draft_base, work.dirty = published.prior, published.draft.revision, False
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
        self.message = f"已完成備稿第 {published.draft.revision} 版。" + note
        self.refresh_ris_state()
        return published

    def _mark_local_published(self, work: Work) -> None:
        try:
            for record in review.load_all(self.review_folder):
                if same(work.target, record.pid, record.acc, record.exam) and record.status != "published":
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
            case = handoff_status.case_state(folder, self.published.case)
            self.ris_state = case.state, case.note
            self.can_retry = bool(pipeline.blocked(folder, self.published)
                                  and not pipeline.blocked(folder, self.published, retry=True)
                                  and self.matches_published())
        except (OSError, ValueError):
            self.ris_state = handoff_status.CHECK, "協作檔無法讀取，請核對"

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
        if self.published is None or self.work is None or self.work.dirty or self.pending:
            return pipeline.Outcome("refused", "請先完成備稿，且沒有未完成的修改或切換。")
        if not self.matches_published():
            return pipeline.Outcome("refused", "畫面內容與已發布的備稿不同，請核對後重新完成備稿。")
        folder, published, target, imaged = self.shared(), self.published, self.work.target, self.work.imaged
        if not folder:
            return pipeline.Outcome("refused", "未設定共用資料夾。")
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
        outcome = pipeline.mark_manual_saved(self.shared(), self.published)
        self.refresh_ris_state()
        return outcome
